"""合成计量和内存请求。禁止真实采集、监听和外联。"""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import history_snapshot as cli
import preview
import quota_preview
import records
from test_preview import in_memory

MAX = 2**53 - 1
PRIVATE = "合成私有文本"


def row(name, total=None):
    return dict(source=name, total=total, count=int(total is not None),
                missing=0, duplicates=0, start="", end="")


class History(unittest.TestCase):
    def use(self, change):
        value = change.start()
        self.addCleanup(change.stop)
        return value

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "AgentWork"
        self.runtime = self.root / "运行时"
        self.target = self.runtime / "历史用量.json"
        self.extra = self.runtime / "历史用量补充.json"
        self.use(patch.object(Path, "home", return_value=self.home))
        self.use(patch.object(records, "local_root", return_value=self.root))
        self.env = self.use(patch.object(os, "getenv", return_value="~/AgentWork"))
        for name in ("socket.socket", "subprocess.Popen", "threading.Thread.start"):
            guard = self.use(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)
        self.codex = Mock(return_value=[row("codex", 11), row("codex_worker"), row("codex_index")])
        self.other = Mock(return_value=[row("opencode", 5), row("opencode_worker"),
                                        row("claude_code"), row("agy", 0)])
        self.use(patch.dict(sys.modules, history_codex=SimpleNamespace(collect=self.codex),
                            history_other=SimpleNamespace(collect=self.other)))
        self.state = preview.source()

    def invoke(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(list(args)), code)
        self.assertNotIn(PRIVATE, out.getvalue() + err.getvalue())
        if code:
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue())
        else:
            self.assertEqual(err.getvalue(), "")
            return json.loads(out.getvalue())

    def test_read_only_scan_start_and_totals(self):
        self.codex.return_value[0].update(start="2024-02-29", end="2024-03-01",
                                          missing=2, duplicates=3)
        with patch.object(cli, "datetime") as clock:
            clock.now.side_effect = [datetime(2024, 3, 1, 8, 9, 59)]
            self.codex.side_effect = lambda h, r: clock.now.called and self.codex.return_value
            result = self.invoke()
        self.codex.assert_called_once_with(self.home, self.root)
        self.other.assert_called_once_with(self.home, self.root)
        self.assertEqual(result, dict(version=1, asOf="2024-03-01 08:09", total=16,
                                      sources=self.codex.return_value + self.other.return_value))
        self.assertFalse(self.root.exists())

    def test_unknown_zero_and_overflow(self):
        self.codex.return_value[0] = row("codex")
        self.other.return_value[0] = row("opencode")
        self.assertEqual(self.invoke()["total"], 0)
        self.other.return_value[-1] = row("agy")
        self.assertIsNone(self.invoke("--write")["total"])
        self.assertIsNone(self.state("")["history"]["total"])
        self.codex.return_value[0] = row("codex", MAX)
        self.assertEqual(self.invoke()["total"], MAX)
        self.other.return_value[-1] = row("agy", 1)
        self.invoke("--write", code=1)
        self.assertIsNone(self.state("")["history"]["total"])

    def test_fixed_root_and_arguments(self):
        self.invoke("--w", code=2)
        self.invoke("--write", PRIVATE, code=2)
        self.env.return_value = str(self.home / "other")
        self.invoke(code=1)
        self.invoke("--write", code=1)
        self.codex.assert_not_called()
        self.assertFalse(self.root.exists())
        with patch.object(records, "local_root", return_value=self.home), \
                patch.object(preview, "fixed_file") as read:
            self.assertNotIn("history", self.state(""))
            read.assert_not_called()

    def test_aggregate_only_and_atomic_replace(self):
        self.invoke("--write")
        old = self.target.stat()
        manual = [row(name, 1) for name in ("agy_local", "hermes", "copilot", "api", "other")]
        self.extra.write_text(json.dumps(dict(version=1, sources=manual)))
        self.extra.chmod(0o600)
        result = self.invoke("--write")
        self.assertEqual(result["total"], 21)
        self.assertEqual(result["sources"][-5:], manual)
        self.assertNotEqual(old.st_ino, self.target.stat().st_ino)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.runtime.stat().st_mode), 0o700)
        self.assertEqual(json.loads(self.target.read_bytes()), result)
        self.assertEqual(self.invoke()["total"], 21)
        self.assertEqual(self.state("")["history"], result)

    def test_bad_supplement_keeps_previous(self):
        previous = self.invoke("--write")
        old = self.target.read_bytes()
        valid = row("api", 1)
        data = dict(version=1, sources=[valid])
        cases = [dict(data, version=True), dict(data, version=2), dict(data, extra=PRIVATE)]
        for items in ([], [valid, valid], [dict(row("api"), count=1)], [row("codex", 2)], [row(PRIVATE, 1)],
                      [valid, dict(row("other", 1), message=PRIVATE)], [dict(valid, count=False)]):
            cases.append(dict(data, sources=items))
        raw = json.dumps(data)
        for payload in [json.dumps(case) for case in cases] + [
                "", "{", '{"version":1,' + raw[1:], raw.replace('"total": 1', '"total": 1.0'),
                raw.replace('"count": 1', '"count": 2, "count": 1'), raw + " " * 16384]:
            self.extra.write_text(payload)
            self.extra.chmod(0o600)
            self.invoke("--write", code=1)
            self.assertEqual(self.target.read_bytes(), old)
        self.assertEqual(self.state("")["history"], previous)

    def test_index_project_and_unknown_reach_get_without_rescan(self):
        self.codex.return_value[2] = dict(row("codex_index", 9), missing=3, duplicates=2,
                                          start="2024-01-01", end="2024-01-02")
        manual = [row("codex_project", 7), dict(row("api"), missing=2), row("hermes", 0)]
        self.runtime.mkdir(parents=True)
        self.extra.write_text(json.dumps(dict(version=1, sources=manual)))
        self.extra.chmod(0o600)
        data = self.invoke("--write")
        self.assertEqual(data["total"], 32)
        self.assertEqual(data["sources"], self.codex.return_value + self.other.return_value + manual)
        self.extra.unlink()
        for _ in range(3):
            status, _, raw = in_memory("/api/state", self.state)
            self.assertEqual((status, json.loads(raw)["history"]), (200, data))
        self.codex.assert_called_once_with(self.home, self.root)
        self.other.assert_called_once_with(self.home, self.root)

    def test_all_unknown_including_supplements_and_real_zero(self):
        for module in (self.codex, self.other):
            module.return_value = [row(item["source"]) for item in module.return_value]
        self.runtime.mkdir(parents=True)
        for key in ("agy_local", "hermes", "copilot", "api", "other", "codex_project"):
            manual = dict(row(key), missing=1)
            self.extra.write_text(json.dumps(dict(version=1, sources=[manual])))
            self.extra.chmod(0o600)
            self.assertIsNone(self.invoke("--write")["total"])
            self.assertEqual(self.state("")["history"]["sources"][-1], manual)
        self.codex.return_value[-1] = row("codex_index", 0)
        self.assertEqual(self.invoke("--write")["total"], 0)
        self.assertEqual(self.state("")["history"]["total"], 0)

    def test_bad_project_and_conflicts_fail_both_paths(self):
        old = self.invoke("--write")
        saved = self.target.read_bytes()
        project = row("codex_project", 4)
        unknown = row("codex_project")
        for manual in ([project, row("other", 2)], [row("other"), unknown], [project, project],
                       [dict(project, note=PRIVATE)], [dict(unknown, count=1)],
                       [dict(unknown, start="2024-01-01", end="2024-01-01")],
                       [dict(project, count=0)], [row("codex_projects", 4)]):
            self.extra.write_text(json.dumps(dict(version=1, sources=manual)))
            self.extra.chmod(0o600)
            self.invoke("--write", code=1)
            self.assertEqual(self.target.read_bytes(), saved)
            total = old["total"] + sum(r["total"] or 0 for r in manual)
            self.target.write_text(json.dumps(dict(old, sources=old["sources"] + manual, total=total)))
            status, _, raw = in_memory("/api/state", self.state)
            self.assertEqual((status, json.loads(raw)["tasks"]), (200, []))
            self.assertNotIn("history", json.loads(raw))
            self.assertNotIn(PRIVATE.encode(), raw)
            self.target.write_bytes(saved)
        self.extra.write_text(json.dumps(dict(version=1, sources=[row("codex_index", 2)])))
        self.invoke("--write", code=1)
        self.assertEqual(self.target.read_bytes(), saved)

    def test_empty_collector_cannot_replace_verified_snapshot(self):
        old = self.invoke("--write")
        saved = self.target.read_bytes()
        a, b = self.codex.return_value, self.other.return_value
        empty_a = [dict(row(r["source"]), missing=1) for r in a]
        empty_b = [row(r["source"]) for r in b]
        for left, right in ((empty_a, empty_b), (empty_a, b), (a, empty_b)):
            self.codex.return_value, self.other.return_value = left, right
            self.invoke("--write", code=1)
            self.assertEqual(self.target.read_bytes(), saved)
            self.assertEqual(self.state("")["history"], old)
        self.codex.return_value = empty_a
        self.assertIsNone(self.invoke()["total"])
        self.extra.write_text(json.dumps(dict(version=1, sources=[row("codex_project", 3)])))
        self.extra.chmod(0o600)
        self.invoke("--write", code=1)
        self.assertEqual(self.target.read_bytes(), saved)
        self.assertEqual(set(self.runtime.iterdir()), {self.target, self.extra})
        # 有证据的零和部分缺项正常发布。
        self.codex.return_value[-1] = row("codex_index", 0)
        self.other.return_value[-1] = row("agy", 0)
        self.assertEqual(self.invoke("--write")["total"], 3)

    def test_bad_new_collector_contract_keeps_old_file(self):
        self.invoke("--write")
        saved = self.target.read_bytes()
        a, b = self.codex.return_value, self.other.return_value
        for module, bad in ((self.codex, a[:2]), (self.codex, a[::-1]),
                            (self.codex, a[:2] + [row("codex_project", 4)]),
                            (self.codex, a[:2] + [dict(a[-1], title=PRIVATE)]),
                            (self.other, None), (self.other, b[:-1]), (self.other, b[::-1])):
            module.return_value = bad
            self.invoke("--write", code=1)
            self.codex.return_value, self.other.return_value = a, b
            self.assertEqual(self.target.read_bytes(), saved)
        self.other.side_effect = RuntimeError(PRIVATE)
        self.invoke("--write", code=1)
        self.assertEqual(self.target.read_bytes(), saved)

    def test_concurrent_change_and_private_diagnostics(self):
        previous = self.invoke("--write")

        def changed(home, root):
            print(PRIVATE)
            print(PRIVATE, file=sys.stderr)
            if not self.extra.exists():
                self.extra.write_text(json.dumps(dict(version=1, sources=[row("api", 8)])))
                self.extra.chmod(0o600)
            return self.codex.return_value

        self.codex.side_effect = changed
        self.invoke("--write", code=1)
        self.assertEqual(self.state("")["history"], previous)
        self.assertEqual(set(self.runtime.iterdir()), {self.target, self.extra})
        self.assertEqual(self.invoke()["total"], 24)
        self.extra.chmod(0o622)
        self.invoke("--write", code=1)
        self.assertEqual(self.state("")["history"], previous)

    def test_formal_module_shares_validated_history(self):
        # 用两张合成卡区分默认选择和指定详情，额度沿用同一回调。
        data = self.invoke("--write")
        saved = self.target.read_bytes()
        ids = ("QA-20240101-01", "QA-20240101-02")
        cards = [dict(动作="开卡", 任务=key, 时间="2024-01-01T00:00:00Z",
                      标题="调整列宽", 项目="项目甲", 来源="QA", 派活人=PRIVATE, 父任务="") for key in ids]
        (self.root / "账本.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cards))
        quota = [{"source": "codex"}]
        state = preview.source(quota=lambda root: quota)
        self.assertEqual(self.state("")["history"], data)

        def check(selected):
            result = state(selected)
            self.assertNotIn(PRIVATE, str(result))
            self.assertEqual(result["quota"], quota)
            self.assertEqual(result["selected"], selected or ids[0])
            tasks = {task["id"]: task["loaded"] for task in result["tasks"]}
            self.assertEqual(tasks, {key: key == result["selected"] for key in ids})
            return result

        with patch.object(preview, "__name__", "_board_taskboard_preview"):
            for selected in ("", ids[1]):
                with patch.object(preview, "fixed_file", wraps=preview.fixed_file) as read:
                    self.assertEqual(check(selected)["history"], data)
                    read.assert_called_once_with(self.target, preview.HISTORY_LIMIT)
            self.assertEqual(self.target.read_bytes(), saved)

            # 同一读取器不得沿用上次成功的值，也不能因快照失效丢掉任务或额度。
            for raw in (b"{", json.dumps(dict(data, total=17)).encode(),
                        json.dumps(dict(data, extra=PRIVATE)).encode(), saved + b" " * 16384):
                self.target.write_bytes(raw)
                self.assertNotIn("history", check(ids[1]))
            self.target.unlink()
            self.assertNotIn("history", check(""))
            self.target.write_bytes(saved)
            self.assertEqual(check(ids[1])["history"], data)

            # 即使默认根有合法快照，绑定其他根的新读取器也不能尝试取文件。
            with patch.object(records, "local_root", return_value=self.home), \
                    patch.object(preview, "fixed_file") as read:
                self.assertEqual(set(preview.source()("")), {"at", "tasks", "selected", "workers"})
                read.assert_not_called()
        self.codex.assert_called_once_with(self.home, self.root)
        self.other.assert_called_once_with(self.home, self.root)

    def test_failure_before_publish(self):
        self.invoke("--write")
        old = self.target.read_bytes()
        for op in ("fsync", "replace"):
            with patch.object(os, op, side_effect=OSError(PRIVATE)):
                self.invoke("--write", code=1)
            self.assertEqual(list(self.runtime.iterdir()), [self.target])
        for rows in ([], [row("api", 1), row("codex_worker")],
                     [row("codex", 1), row("codex", 2)], [dict(row("codex"), text=PRIVATE), row("codex_worker")]):
            self.codex.return_value = rows
            self.invoke("--write", code=1)
        self.codex.side_effect = RuntimeError(PRIVATE)
        self.invoke("--write", code=1)
        self.assertEqual(self.target.read_bytes(), old)

    def test_file_links_and_special_files(self):
        value = self.invoke("--write")
        saved = self.home / "saved"
        self.target.rename(saved)
        for path in (self.extra, self.target):
            for create in (os.symlink, os.link):
                create(saved, path)
                self.invoke("--write", code=1)
                self.assertNotIn("history", self.state(""))
                path.unlink()
            os.mkfifo(path)
            self.invoke("--write", code=1)
            self.assertNotIn("history", self.state(""))
            path.unlink()
        self.assertEqual(json.loads(saved.read_bytes()), value)
        saved.rename(self.target)
        for path in (self.runtime, self.root):
            dest = self.home / "moved"
            path.rename(dest)
            path.symlink_to(dest, target_is_directory=True)
            self.invoke("--write", code=1)
            # 根变成链接时，任务层本身也会拒绝，单独核对历史读取器。
            with self.assertRaises((OSError, ValueError)):
                preview._history(self.root)
            path.unlink()
            dest.rename(path)

    def test_bad_snapshot_omitted_without_cache_or_leaks(self):
        data = self.invoke("--write")
        self.assertEqual(self.state("")["history"], data)
        first, *rest = data["sources"]
        bad = [dict(version=True), dict(total=True), dict(total=15), dict(total=None),
               dict(asOf="2024-02-30 09:19"), dict(asOf="9999-12-31 23:59"), dict(asOf=""),
               dict(extra=PRIVATE), dict(sources=[]), dict(sources=[first, first], total=22)]
        for change in (dict(source=PRIVATE), dict(text=PRIVATE), dict(count=0),
                       dict(missing=-1), dict(total=11.0), dict(duplicates=MAX+1),
                       dict(start="2023-02-29", end="2024-03-01"), dict(start="2024-02-29"),
                       dict(start="2024-03-01", end="2024-02-29"),
                       dict(start="2000-01-01", end="9999-01-01")):
            bad.append(dict(sources=[dict(first, **change)] + rest))
        raw = json.dumps(data).encode()
        for payload in [json.dumps(dict(data, **change)).encode() for change in bad] + [
                b"\xff", b'{"total":16,' + raw[1:], raw + b" " * 16384, b"[" * 2000,
                raw.replace(b'"total": 16', b'"total": NaN'), raw.replace(b"16", b"9"*1024, 1)]:
            self.target.write_bytes(payload)
            self.assertNotIn("history", self.state(""))
        self.target.write_bytes(raw)
        self.assertEqual(self.state("")["history"], data)

    def test_preview_quota_and_routes_are_independent(self):
        data = self.invoke("--write")
        with patch.object(preview, "PreviewServer") as server, patch.object(quota_preview, "_read", return_value=[]):
            self.assertEqual(quota_preview.main([]), 0)
            port, state = server.call_args.args
            self.assertEqual(port, 8791)
            status, _, body = in_memory("/api/state", state)
            self.assertEqual((status, json.loads(body)["history"]), (200, data))
            self.assertEqual(in_memory("/api/state?write=1", state)[0], 400)
            self.assertEqual(in_memory("/api/state", state, method="POST")[0], 405)
        self.assertEqual(preview.source(quota=Mock(side_effect=ValueError))("")["history"], data)
        self.target.unlink()
        result = preview.source(quota=lambda root: [1])("")
        self.assertEqual((result["tasks"], result["quota"]), ([], [1]))
        self.assertNotIn("history", result)
        self.assertEqual(self.codex.call_count, 1)
        self.assertEqual(self.other.call_count, 1)


if __name__ == "__main__":
    unittest.main()
