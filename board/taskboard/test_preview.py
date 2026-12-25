"""离线回归。只在入口提供的私有 TMPDIR 写合成夹具，不创建监听。"""
import argparse
import ast
from collections import Counter
from contextlib import redirect_stderr
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4
from unittest.mock import call, patch

import candidate
import preview
import records
from state import State, local

FRAMEWORK = Path(__file__).resolve().parents[2]
BASE = 1704067200
A = "QA-20240101-01"
B = A + "-A"
C = A + "-B"
D = "QA-20240101-02"
HIDDEN = "不可外显占位内容"


def iso(offset):
    return datetime.fromtimestamp(BASE + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def lines(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def tasks_by_id(state):
    return {item["id"]: item for item in state["tasks"]}


def in_memory(target, state, *, headers=None, method="GET"):
    """运行真实标准库 HTTP 解析器及处理器，传输层完全是内存字节流。"""
    authority = "127.0.0.1:8790"
    if headers is None:
        headers = ["Host: " + authority]
    request = (" ".join([method, target, "HTTP/1.1"]) + "\r\n" + "\r\n".join(headers) + "\r\n\r\n")
    output = io.BytesIO()

    class MemoryHandler(preview.PreviewHandler):
        def setup(self):
            self.rfile = io.BytesIO(request.encode("ascii"))
            self.wfile = output

        def finish(self):
            pass

    server = SimpleNamespace(authority=authority, state=state)
    MemoryHandler(None, ("127.0.0.1", 1), server)
    raw = output.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split()[1]), head.decode("ascii"), body


class Fixture(unittest.TestCase):
    def setUp(self):
        for blocker in (patch("os.kill", side_effect=AssertionError("禁止访问进程")),
                        patch("subprocess.Popen", side_effect=AssertionError("禁止启动进程")),
                        patch("socket.socket", side_effect=AssertionError("禁止联网")),
                        patch("threading.Thread.start", side_effect=AssertionError("禁止后台线程"))):
            blocker.start()
            self.addCleanup(blocker.stop)
        self.api = candidate.Candidate(FRAMEWORK)
        self.original_probe = self.api.board.proc_alive
        probe = patch.object(self.api.board, "proc_alive", return_value=None)
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        temporary = tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.delivery = self.root / "交付"
        self.delivery.mkdir()
        self.ledger = self.root / "账本.jsonl"
        self.ledger.write_bytes(b"")
        with patch.object(records, "Candidate", return_value=self.api), \
                patch.object(records, "local_root", side_effect=AssertionError("禁止访问宿主")):
            self.state = State(FRAMEWORK, fixture_root=self.root)

    def event(self, key, action, offset=0, **extra):
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(lines([dict(任务=key, 动作=action, 时间=iso(offset), **extra)]))

    def card(self, key=A, parent="", title="调整列表的列宽", project="项目甲", offset=0):
        self.event(key, "开卡", offset, 标题=title, 项目=project, 父任务=parent, 派活人=HIDDEN, 来源="QA")

    def registry(self, entries):
        folder = self.root / "配置"
        folder.mkdir(exist_ok=True)
        file = folder / "项目表.json"
        file.write_text(json.dumps({"项目": entries, "主对话": {"名称": HIDDEN}}, ensure_ascii=False),
                        encoding="utf-8")
        return file

    def receipt(self, key=A, rnd="r1", start=10, end=130, **extra):
        folder = self.delivery / key / rnd
        folder.mkdir(parents=True, exist_ok=True)
        row = dict(任务编号=key, 轮次编号=rnd, 工人="codex", 状态="执行完成", 开始=iso(start),
                   结束=iso(end), 退出码=0, 执行命令数=4, 模型=HIDDEN)
        row.update(extra)
        (folder / "回执.json").write_text(json.dumps(row), encoding="utf-8")
        return folder

    def info(self, key=A, rnd="r1", **extra):
        folder = self.delivery / key / rnd
        folder.mkdir(parents=True, exist_ok=True)
        row = dict(任务编号=key, 轮次编号=rnd, 工人="codex", 进程号=12345, 开始=iso(5))
        row.update(extra)
        (folder / "运行信息.json").write_text(json.dumps(row), encoding="utf-8")
        return folder

    def activity(self, folder, timestamp=70):
        events = [{"type": "item.completed", "timestamp": iso(timestamp),
                   "item": {"type": "file_change", "id": "change", "changes": [
                       {"kind": "update", "path": HIDDEN + ".py"}], "content": HIDDEN}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": HIDDEN}}]
        (folder / "events.jsonl").write_text(lines(events), encoding="utf-8")

    def test_empty_snapshot_and_original_field_types(self):
        empty = self.state()
        self.assertEqual(set(empty), {"at", "selected", "workers", "tasks"})
        self.assertEqual((empty["tasks"], empty["workers"], empty["selected"]), ([], 0, ""))
        datetime.strptime(empty["at"], "%Y-%m-%d %H:%M")
        self.card()
        self.receipt()
        self.card(D)
        state = self.state()
        self.assertEqual(state["selected"], A)
        for task in state["tasks"]:
            strings = ("id title project projectKind thread state owner goal next action updated parent "
                       "actionAt worker model effort modelNote").split()
            self.assertEqual(set(task), set(strings + ["rounds", "demo", "loaded"]))
            self.assertTrue(all(type(task[k]) is str for k in strings))
            self.assertEqual(task["projectKind"], "named")
            self.assertTrue(type(task["demo"]) is bool and type(task["loaded"]) is bool)
            self.assertEqual(task["loaded"], task["id"] == A)
            self.assertIsInstance(task["rounds"], list)
            for row in task["rounds"]:
                self.assertEqual(set(row), {"label", "time", "summary", "verdict", "events", "files",
                                                "rid", "roundKey", "worker", "model", "effort", "modelNote"})
                self.assertIs(type(row["roundKey"]), str)
                self.assertEqual(row["roundKey"], "")
                for k in ("label", "time", "summary", "verdict", "rid", "worker", "model", "effort", "modelNote"):
                    self.assertIs(type(row[k]), str)
                self.assertTrue(all(isinstance(e, str) for e in row["events"]))
                for f in row["files"]:
                    self.assertEqual(set(f), {"name", "body"})
                    self.assertTrue(all(isinstance(v, str) for v in f.values()))
        self.assertEqual(tasks_by_id(state)[D]["rounds"], [])

    def test_manual_parent_and_unrelated_similar_number(self):
        self.card()
        self.card(B, parent=A, title="检查数据")
        self.card(C)
        self.receipt(B)
        state = self.state(A)
        rows = tasks_by_id(state)
        self.assertEqual(rows[A]["state"], "待派")
        self.assertEqual(rows[A]["owner"], "")
        self.assertIn("1 项子任务", rows[A]["action"])
        self.assertEqual(rows[B]["parent"], A)
        self.assertEqual(rows[C]["parent"], "")
        self.assertIn("调整列表的列宽", rows[B]["goal"])
        self.assertEqual(state["workers"], 0)

    def test_ledger_verdict_beats_performance_and_receipt(self):
        for key in (A, B, C, D):
            self.card(key)
            self.receipt(key)
        self.event(A, "完成", 200, 结论="通过", 摘要="12项测试全部通过")
        self.event(B, "完成", 200, 结论="未通过", 摘要=HIDDEN)
        self.event(C, "卡住", 200, 原因=HIDDEN)
        self.event(D, "放弃", 200, 原因=HIDDEN)
        (self.root / "表现记录.jsonl").write_text(lines([
            dict(任务号=A, 轮次="r1", 通过验收=False), dict(任务号=B, 轮次="r1", 通过验收=True)]))
        state = self.state(A)
        rows = tasks_by_id(state)
        self.assertEqual([rows[key]["state"] for key in (A, B, C, D)],
                         ["已完成", "已结案未通过", "受阻", "已终止"])
        self.assertEqual(rows[B]["rounds"][0]["verdict"], "验收结论为未通过")
        self.assertIn("12 项测试通过", rows[A]["rounds"][0]["files"][0]["body"])
        self.assertNotIn(HIDDEN, json.dumps(state, ensure_ascii=False))

    def test_closure_source_is_the_designated_object_only(self):
        self.card()
        self.receipt(模型="first")
        self.event(A, "完成", 160, 结论="通过", 摘要="检查通过", 轮次="r1")
        (self.delivery / A / "r2").mkdir()
        for failed in (False, True):
            if failed:
                self.receipt(rnd="r2", start=220, end=290, 状态="失败", 退出码=1, 模型="second")
            tasks = self.state.records.tasks()
            task = tasks[A]
            first, other = sorted(task["轮次"], key=lambda row: row["轮次"])
            if "_结案轮" in task:
                # 合入 H2 后，先验证实际合并输出，再独立检验详情层。
                self.assertIs(task["_结案轮"], first)
                self.assertIs(task["_当前"], first)
                self.assertEqual((first["验收"], other["验收"]), ("通过", None))
                result = tasks_by_id(self.state(A))[A]
                self.assertEqual((result["state"], result["model"]), ("已完成", "first"))
                rows = {r["rid"]: r for r in result["rounds"]}
                self.assertIn(local(BASE + 160) + " 账本结案", rows["r1"]["events"])
                self.assertNotIn("账本", str(rows["r2"]))
                self.assertEqual(rows["r2"]["verdict"], "")
            # 从合并边界注入 H2 返回值，另让当前轮不同以单独验证详情归属。
            task["_当前"] = other
            first["验收"], other["验收"] = "通过", None
            with patch.object(self.state.records, "tasks", return_value=tasks):
                for ref in (first, None, dict(first)):
                    task["_结案轮"] = ref
                    result = self.state(A)["tasks"][0]
                    self.assertEqual(result["state"], "已完成")
                    rows = {r["rid"]: r for r in result["rounds"]}
                    self.assertEqual(local(BASE + 160) + " 账本结案" in rows["r1"]["events"], ref is first)
                    self.assertEqual("账本摘要 · 检查通过" in rows["r1"]["events"], ref is first)
                    self.assertNotIn("账本", str(rows["r2"]))
                    self.assertEqual(rows["r2"]["verdict"], "")
                    if not failed:
                        self.assertEqual(rows["r2"]["files"], [])
                task["_当前"] = first
                del task["_结案轮"]
                self.assertIn("账本结案", str(self.state(A)["tasks"][0]["rounds"]))
                task["_结案轮"] = first
                task["看板"]["状态"] = "ready"
                self.assertNotIn("账本结案", str(self.state(A)["tasks"][0]["rounds"]))

    def test_pending_failed_round_and_explicit_input(self):
        for key in (A, B, C, D):
            self.card(key)
            self.receipt(key)
        self.event(D, "卡住", 200, 原因="需要输入：" + HIDDEN)
        (self.root / "表现记录.jsonl").write_text(lines([
            dict(任务号=B, 轮次="r1", 通过验收=False), dict(任务号=C, 轮次="r1", 通过验收=True)]))
        rows = tasks_by_id(self.state(A))
        self.assertEqual([rows[item]["state"] for item in (A, B, C, D)],
                         ["待验收", "受阻", "待核实", "待决定"])
        self.assertEqual(rows[A]["rounds"][0]["verdict"], "")
        self.assertNotIn("通过", rows[A]["rounds"][0]["files"][0]["body"])
        self.assertNotIn(HIDDEN, json.dumps(rows, ensure_ascii=False))

    def test_reopen_does_not_reuse_previous_cycle(self):
        self.card()
        self.receipt(rnd="r9")
        self.event(A, "完成", 200, 结论="通过", 摘要="测试通过")
        self.assertEqual(self.state()["tasks"][0]["state"], "已完成")
        self.event(A, "恢复", 300, 轮次="r10")
        waiting = self.state()["tasks"][0]
        self.assertEqual((waiting["state"], waiting["modelNote"]), ("待派", "未派发"))
        self.assertEqual(waiting["rounds"][0]["verdict"], "验收结论为通过")
        self.receipt(rnd="r10", start=300, end=500)
        task = self.state()["tasks"][0]
        self.assertEqual(task["state"], "待验收")
        self.assertEqual([row["label"] for row in task["rounds"]], ["r10", "r9"])
        current, old = task["rounds"]
        self.assertEqual([current["verdict"], old["verdict"]], ["", "验收结论为通过"])
        fact = local(BASE + 200) + " 账本历史结案 · 验收结论为通过"
        self.assertIn(fact, old["events"])
        self.assertIn(fact, old["files"][0]["body"])
        self.assertNotIn("暂无本轮验收记录", old["files"][0]["body"])
        self.assertIn("暂无本轮验收记录", current["files"][0]["body"])
        self.assertNotIn("通过", str(current))
        self.assertNotIn("测试通过", str(task))

    def test_history_repeated_reopen_and_final_closure(self):
        self.card()
        self.card(B)
        self.receipt(rnd="r9")
        self.event(A, "完成", 180, 结论="未通过", 摘要=HIDDEN)
        self.event(A, "恢复", 240, 轮次="r2", 原因=HIDDEN)
        self.receipt(rnd="r2", start=240, end=350)
        self.event(A, "完成", 420, 结论="通过", 摘要=HIDDEN)
        self.event(A, "恢复", 480, 轮次="r3")
        self.receipt(rnd="r3", start=490, end=600)
        self.event(A, "完成", 700, 结论="未通过", 摘要=HIDDEN)
        light = tasks_by_id(self.state(B))[A]
        full = tasks_by_id(self.state(A))[A]
        for task in (light, full):
            self.assertEqual(task["state"], "已结案未通过")
            self.assertEqual([r["rid"] for r in task["rounds"]], ["r3", "r2", "r9"])
            self.assertEqual([r["verdict"] for r in task["rounds"]],
                             ["验收结论为未通过", "验收结论为通过", "验收结论为未通过"])
            self.assertNotIn(HIDDEN, str(task))
        self.assertFalse(any(r["files"] or r["events"] for r in light["rounds"]))
        for index, offset in ((1, 420), (2, 180)):
            stamp = local(BASE + offset) + " 账本历史结案"
            self.assertIn(stamp, light["rounds"][index]["summary"])
            self.assertIn(stamp, full["rounds"][index]["files"][0]["body"])
        self.assertNotIn("历史结案", str(full["rounds"][0]))
        self.assertIn(local(BASE + 700) + " 账本结案", full["rounds"][0]["events"])

    def test_history_ambiguous_or_absent_round_stays_at_task_level(self):
        for key in (A, B):
            self.card(key)
            self.event(key, "完成", 300, 结论="未通过", 摘要=HIDDEN)
            self.event(key, "恢复", 400, 轮次="r3", 原因=HIDDEN)
        self.receipt()
        self.receipt(rnd="r2", start=140, end=220)
        self.receipt(rnd="r3", start=401, end=500)
        (self.root / "表现记录.jsonl").write_text(lines([dict(任务号=A, 轮次="r1", 通过验收=True)]))
        for selected in (A, B):
            rows = tasks_by_id(self.state(selected))
            self.assertEqual((rows[A]["state"], rows[B]["state"]), ("待验收", "待派"))
            self.assertEqual(rows[B]["rounds"], [])
            self.assertEqual([r["verdict"] for r in rows[A]["rounds"]], ["", "", "验收结论为通过"])
            for task in rows.values():
                self.assertEqual(task["goal"].count("账本历史结案"), 1)
                self.assertIn("轮次未确定", task["goal"])
                self.assertIn(local(BASE + 300) + " · 验收结论为未通过", task["goal"])
                self.assertNotIn("未通过", str(task["rounds"]) + task["action"])
                self.assertNotIn(HIDDEN, str(task))

    def test_history_unreliable_matching_never_assigns_to_new_round(self):
        for key in (A, B, C, D):
            self.card(key)
            if key == D:
                self.event(key, "备注", 140, 内容="回执例外：" + HIDDEN, 轮次清单=["r1"])
            self.event(key, "完成", 180, 结论="通过", 摘要=HIDDEN)
            self.event(key, "恢复", 240, 轮次="r2")
            self.receipt(key, "r2", start=250, end=350)
        self.receipt(A, 结束=None)
        self.receipt(B, 任务编号=C)
        self.receipt(C, end=190)
        self.receipt(D)
        for key in (A, B, C, D):
            task = tasks_by_id(self.state(key))[key]
            self.assertEqual(task["state"], "待验收")
            self.assertIn("账本历史结案", task["goal"])
            self.assertIn("验收结论为通过", task["goal"])
            self.assertFalse(any(r["verdict"] for r in task["rounds"]))
            self.assertNotIn("历史结案", str(task["rounds"]))
            self.assertNotIn(HIDDEN, str(task))

    def test_history_no_completion_or_conflicting_round_review(self):
        for key in (A, B):
            self.card(key)
            self.receipt(key)
        self.event(A, "放弃", 180, 原因=HIDDEN, 结论="通过")
        self.event(B, "完成", 180, 结论="通过", 摘要=HIDDEN)
        for key in (A, B):
            self.event(key, "恢复", 240, 轮次="r2")
        (self.root / "表现记录.jsonl").write_text(lines([dict(任务号=B, 轮次="r1", 通过验收=False)]))
        first = tasks_by_id(self.state(A))[A]
        self.assertEqual(first["rounds"][0]["verdict"], "")
        self.assertNotIn("历史结案", str(first))
        self.assertIn("暂无本轮验收记录", first["rounds"][0]["files"][0]["body"])
        other = tasks_by_id(self.state(B))[B]
        self.assertEqual(other["state"], "待派")
        self.assertIn("验收结论为通过", other["goal"])
        self.assertIn("轮次验收记录 · 验收结论为未通过", other["rounds"][0]["files"][0]["body"])
        self.assertNotIn(HIDDEN, str(other))

    def test_history_clock_or_identity_conflict_keeps_only_the_fact(self):
        for key in (A, B, C, D):
            self.card(key)
            self.receipt(key)
            extra = {"轮次": "r3"} if key == D else {}
            self.event(key, "完成", 180, 结论="通过", 摘要=HIDDEN, **extra)
            self.event(key, "恢复", 150 if key == A else 180, 轮次="r3")
            self.receipt(key, "r3", start=140 if key == B else 200, end=300)
        # 同秒无锚点的瞬时回执不能排除属于旧周期。
        self.receipt(C, "r2", start=180, end=180)
        for key in (A, B, C, D):
            task = tasks_by_id(self.state(key))[key]
            self.assertEqual(task["state"], "待验收")
            self.assertIn(local(BASE + 180) + " · 验收结论为通过", task["goal"])
            self.assertNotIn("通过", str(task["rounds"]))
            self.assertNotIn(HIDDEN, str(task))

    def test_history_rejects_non_enum_without_echo_or_stale_data(self):
        self.card()
        self.receipt()
        self.event(A, "备注", 170, 内容=HIDDEN, 结论="通过")
        task = self.state()["tasks"][0]
        self.assertEqual(task["rounds"][0]["verdict"], "")
        self.assertNotIn(HIDDEN, str(task))
        self.event(A, "完成", 180, 结论="通过" + HIDDEN, 摘要=HIDDEN)
        self.event(A, "恢复", 300, 轮次="r2")
        self.assertEqual(in_memory("/api/state?id=" + A, self.state)[::2], (503, preview.UNAVAILABLE))

    def test_unconfirmed_and_cross_task_receipt(self):
        self.card()
        self.info()
        self.card(B)
        self.receipt(B, 任务编号=C)
        self.card(C)
        self.receipt(C, 退出码=1)
        result = self.state(B)
        rows = tasks_by_id(result)
        self.assertIsNone(result["workers"])
        for item in rows.values():
            self.assertEqual(item["state"], "待核实")
        self.assertEqual([rows[key]["owner"] for key in (A, B, C)], ["codex", "", "codex"])
        self.assertIn("不符", rows[B]["action"])
        self.assertEqual(rows[B]["rounds"][0]["files"], [])
        self.assertNotIn("4 次", str(rows[C]))

    def test_legacy_event_only_is_not_execution_proof(self):
        self.card()
        folder = self.delivery / A / "r1"
        folder.mkdir(parents=True)
        self.assertEqual(self.state()["tasks"][0]["state"], "待派")
        self.activity(folder)
        with patch.object(self.api.activity, "describe", side_effect=AssertionError("无读取依据")):
            result = self.state()
        self.assertEqual(result["workers"], 0)
        task = result["tasks"][0]
        self.assertEqual((task["state"], task["actionAt"], task["owner"]), ("待核实", "", ""))
        self.assertEqual(task["rounds"][0]["time"], "")
        self.assertEqual(task["rounds"][0]["files"], [])

    def test_empty_slot_does_not_outrank_recorded_delivery(self):
        self.card()
        self.receipt()
        self.card(B, offset=600)
        (self.delivery / B / "r1").mkdir(parents=True)
        self.assertEqual(self.state()["selected"], A)
        self.assertEqual(self.state(B)["selected"], B)
        self.event(B, "完成", 700, 结论="通过", 摘要="")
        self.assertEqual(self.state()["selected"], B)

    def test_confirmed_branch_with_injected_evidence_only(self):
        self.card()
        self.info()
        self.card(D, offset=300)
        self.receipt(D, start=310, end=410)
        # 只替代合成候选的核对返回值，不进行系统进程探测。
        with patch.object(self.api.board, "proc_alive", return_value=True):
            state = self.state()
        self.assertEqual((state["workers"], state["selected"]), (1, A))
        self.assertEqual(tasks_by_id(state)[A]["state"], "进行中")
        self.assertEqual(tasks_by_id(state)[A]["owner"], "codex")

    def test_verified_interruption_branch_with_synthetic_result(self):
        self.card()
        self.info()
        with patch.object(self.api.board, "proc_alive", return_value=False):
            state = self.state()
        self.assertEqual(state["workers"], 0)
        self.assertEqual(state["tasks"][0]["state"], "失联")

    def test_details_for_one_id_only_and_switch(self):
        for key in (A, B):
            self.card(key)
            self.activity(self.receipt(key))
            self.receipt(key, "r2", 200, 400 if key == A else 500)
        with patch.object(self.api.activity, "describe", wraps=self.api.activity.describe) as fn:
            for request, selected in ((A, A), (B, B), (D, B), ("", B)):
                fn.reset_mock()
                state = self.state(request)
                self.assertEqual(state["selected"], selected)
                self.assertEqual([call.args[0]["任务"] for call in fn.call_args_list], [selected, selected])
                self.assertTrue(all(call.kwargs == {"live": False} for call in fn.call_args_list))
                for task in state["tasks"]:
                    self.assertEqual(task["loaded"], task["id"] == selected)
                    self.assertEqual(len(task["rounds"]), 2)
                    for row in task["rounds"]:
                        self.assertEqual(bool(row["files"]), task["loaded"])
                        self.assertEqual(bool(row["events"]), task["loaded"])
                    self.assertEqual(task["actionAt"], "")  # 历史轮的动作不借给当前轮

    def test_activity_is_fixed_vocabulary_and_timestamped(self):
        self.card()
        folder = self.receipt(结果sha256="d" * 64)
        self.activity(folder)
        task = self.state()["tasks"][0]
        self.assertNotIn("修改文件", task["action"])
        self.assertEqual(task["actionAt"], "")
        event = local(BASE + 70) + " 上次活动 · 修改文件"
        self.assertIn(event, task["rounds"][0]["events"])
        body = task["rounds"][0]["files"][0]["body"]
        self.assertIn(event, body)
        self.assertIn("1 步操作", body)
        self.assertIn("校验值", body)
        self.assertNotIn(HIDDEN, str(task))
        self.assertNotIn("d" * 64, str(task))
        self.activity(folder, 500)
        task = self.state()["tasks"][0]
        self.assertEqual(task["actionAt"], "")
        self.assertNotIn("修改文件", str(task))

    def test_selection_keeps_list_search_and_latest_action_stable(self):
        times = {A: 70, B: 670}
        for key, stamp in times.items():
            self.card(key)
            self.activity(self.receipt(key, start=stamp - 40, end=stamp + 40), stamp)
        for live in (False, True):
            if live:
                self.card(C)
                self.probe.return_value = True
                self.activity(self.info(C, 开始=iso(810)), 850)
            baseline = None
            with patch("state.time.time", return_value=BASE + 900), \
                    patch.object(self.api.activity, "describe", wraps=self.api.activity.describe) as calls:
                for key in (B, A, B):
                    calls.reset_mock()
                    status, _, payload = in_memory("/api/state?id=" + key, self.state)
                    self.assertEqual(status, 200)
                    state = json.loads(payload)
                    self.assertEqual((state["selected"], state["workers"]), (key, int(live)))
                    self.assertEqual([(c.args[0]["任务"], c.kwargs["live"]) for c in calls.call_args_list],
                                     ([(C, True)] if live else []) + [(key, False)])
                    self.assertEqual([t["id"] for t in state["tasks"] if "修改文件" in t["action"]],
                                     [C] if live else [])
                    self.assertEqual(max(t["actionAt"] for t in state["tasks"]), local(BASE + 850) if live else "")
                    event = local(BASE + times[key]) + " 上次活动 · 修改文件"
                    self.assertIn(event, tasks_by_id(state)[key]["rounds"][0]["events"])
                    self.assertNotIn(HIDDEN, str(state))
                    # 除展开标志和详情数组外，全表（含顺序、轻量摘要）逐字段相同。
                    for task in state["tasks"]:
                        selected = task["id"] == key
                        self.assertEqual(task.pop("loaded"), selected)
                        for row in task["rounds"]:
                            self.assertEqual(bool(row.pop("events")), selected)
                            self.assertEqual(bool(row.pop("files")), selected)
                    if baseline is None:
                        baseline = state["tasks"]
                    self.assertEqual(state["tasks"], baseline)

    def test_unknown_fields_and_text_are_not_disclosed(self):
        self.card(title="账号" + HIDDEN, project=HIDDEN)
        self.event(A, "备注", 5, 内容=HIDDEN)
        folder = self.receipt(附加=HIDDEN, 结果sha256=HIDDEN, threadId=HIDDEN, 用量={"备注": HIDDEN})
        self.event(A, "完成", 250, 结论="通过", 摘要=HIDDEN)
        for name in ("任务.txt", "结果.txt", "stderr.log", "其他.txt"):
            (folder / name).write_text(HIDDEN)
        self.activity(folder)
        touched = []
        original = os.open

        def observe(name, *args, **kwargs):
            touched.append(name)
            return original(name, *args, **kwargs)

        with patch.object(os, "open", side_effect=observe):
            result = self.state()
        self.assertFalse({"任务.txt", "结果.txt", "stderr.log", "其他.txt"} & set(touched))
        self.assertNotIn(HIDDEN, json.dumps(result, ensure_ascii=False))
        self.assertNotIn("threadId", str(result))
        self.assertEqual(result["tasks"][0]["thread"], "")

    def test_ledger_project_and_title_are_exact_without_registry(self):
        self.card(A, title="核对任务列表", project="Group R&D + 2.0")
        self.card(B, title="整理" + HIDDEN + "用例", project=HIDDEN)
        self.card(C, title="<b>" + HIDDEN + "</b>", project=HIDDEN)
        self.card(D, title="检查记录", project=HIDDEN + "二")
        rows = tasks_by_id(self.state())
        self.assertEqual((rows[A]["project"], rows[A]["goal"]), ("Group R&D + 2.0", "核对任务列表"))
        self.assertEqual(rows[B]["project"], rows[C]["project"])
        self.assertEqual(rows[D]["project"], "未归类")
        self.assertEqual(rows[B]["title"], "未归类 · " + B)
        self.assertNotEqual(rows[B]["title"], rows[C]["title"])
        self.assertNotIn(HIDDEN, str(rows))
        self.assertNotIn("<b>", str(rows))
        self.assertFalse(any(t["thread"] for t in rows.values()))

    def test_project_kind_collisions_across_list_and_detail(self):
        names = ("未归类", "未填项目", "名称受限")
        blank, restricted = "QA-20240101-03", "QA-20240101-04"
        self.card(A, project=names[0])
        self.card(B, parent=A, project="")
        self.card(C, parent=A, project=HIDDEN)
        self.card(D, project=names[1])
        self.card(blank, project=" \t\u3000\n")
        self.card(restricted, project=" 未归类")
        other = "QA-20240101-05"
        self.card(other, project=names[2])
        ids = [str(uuid4()) for _ in names]
        table = {name: {"负责对话": "同名", "讨论串ID": ident}
                 for name, ident in zip(names, ids)}
        self.registry({**table, "": table[names[0]], HIDDEN: table[names[0]]})
        expected = {("named", names[0]): {A}, ("named", names[1]): {D}, ("named", names[2]): {other},
                    ("missing", "未归类"): {B, blank}, ("withheld", "未归类"): {C, restricted}}
        for selected in ("", B, C, A):
            with self.subTest(selected=selected):
                path = "/api/state" + ("?id=" + selected if selected else "")
                code, _, data = in_memory(path, self.state)
                self.assertEqual(code, 200)
                snapshot = json.loads(data)
                rows = tasks_by_id(snapshot)
                groups = {}
                for key, row in rows.items():
                    groups.setdefault((row["projectKind"], row["project"]), set()).add(key)
                self.assertEqual(groups, expected)
                self.assertEqual([k for k, row in rows.items() if row["loaded"]], [selected or A])
                threads = {rows[k]["thread"] for k in (A, D, other)}
                self.assertNotIn("", threads)
                self.assertEqual(len(threads), 3)
                self.assertTrue(all(rows[k]["thread"] == "" for k in (B, C, blank, restricted)))
                self.assertFalse(any(s in str(snapshot) for s in [HIDDEN, *ids]))
                self.assertNotIn(HIDDEN, str(self.state.records.index))

    def test_project_kind_refresh_does_not_reuse_same_display_value(self):
        self.registry({"未归类": {"负责对话": "甲", "讨论串ID": str(uuid4())}})
        for raw, kind in (("未归类", "named"), ("", "missing"), (HIDDEN, "withheld"),
                          ("\u3000", "missing"), ("未归类", "named")):
            self.ledger.write_bytes(b"")
            self.card(A, project=raw)
            self.card(B, parent=A, project="未归类")
            rows = tasks_by_id(self.state(A))
            self.assertEqual((rows[A]["projectKind"], rows[A]["project"]), (kind, "未归类"))
            self.assertEqual(rows[B]["projectKind"], "named")
            self.assertTrue(rows[B]["thread"])
            self.assertEqual(rows[A]["thread"], rows[B]["thread"] if kind == "named" else "")
            self.assertEqual(bool(rows[A]["owner"]), kind == "named")
            self.assertNotIn(HIDDEN, str(rows))

    def test_project_counts_follow_present_categories_only(self):
        def counts():
            rows = self.state()["tasks"]
            names = {r["project"] for r in rows if r["projectKind"] == "named"}
            return len(names), Counter(r["projectKind"] for r in rows if r["projectKind"] != "named")

        self.assertEqual(counts(), (0, {}))
        for key, raw in ((A, ""), (B, " "), (C, "\u3000")):
            self.card(key, project=raw)
        self.assertEqual(counts(), (0, {"missing": 3}))
        for i in range(13):
            self.card("QA-20240101-%02d" % (10 + i), project="组 %d" % i)
        self.card(D, project="组 0")
        self.assertEqual(counts(), (13, {"missing": 3}))
        self.card("QA-20240101-30", project=HIDDEN)
        self.assertEqual(counts(), (13, {"missing": 3, "withheld": 1}))

    def test_unsafe_ledger_id_fails_without_reflection(self):
        self.card(HIDDEN)
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))

    def test_signed_metadata_cache_refresh_and_removal(self):
        self.card()
        file = self.receipt() / "回执.json"
        with patch.object(records, "read_fixed", wraps=records.read_fixed) as read:
            self.assertEqual(self.state()["tasks"][0]["state"], "待验收")
            self.assertEqual(read.call_count, 2)
            read.reset_mock()
            self.state()
            self.assertEqual(read.call_count, 0)
            self.receipt(状态="超时", 退出码=1)
            self.assertEqual(self.state()["tasks"][0]["state"], "受阻")
            self.assertEqual(read.call_count, 1)
            file.unlink()
            self.assertEqual(self.state()["tasks"][0]["state"], "待派")
            self.event(A, "完成", 300, 结论="未通过", 摘要="")
            self.assertEqual(self.state()["tasks"][0]["state"], "已结案未通过")

    def test_source_failure_returns_503_then_recovers(self):
        self.card()
        self.assertEqual(in_memory("/api/state", self.state)[0], 200)
        valid = self.ledger.read_bytes()
        self.ledger.write_bytes(valid[:-1])
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        self.ledger.write_bytes(valid)
        target = self.receipt() / "回执.json"
        target.write_bytes(b"{")
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        self.receipt()
        self.assertEqual(in_memory("/api/state", self.state)[0], 200)

    def test_missing_ledger_is_empty_and_bad_performance_is_unavailable(self):
        self.card()
        self.receipt()
        self.assertTrue(self.state()["tasks"])
        self.ledger.unlink()
        code, _, data = in_memory("/api/state", self.state)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["tasks"], [])
        self.card()
        (self.root / "表现记录.jsonl").write_text(HIDDEN)
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))

    def test_no_unapproved_entrypoints_or_wall_clock_for_missing_times(self):
        self.card()
        self.receipt(开始=None, 结束=None)
        api = self.api
        for name in ("build_state", "build_task", "main", "scan_rounds", "load_body",
                     "read_text", "probe_deliver", "parse_events", "health_loop", "keys", "subprocess"):
            self.assertFalse(hasattr(api.board, name))
        self.assertTrue(callable(api.activity.execution.capture_directory))
        self.assertEqual(os.environ["BOARD_NO_BACKGROUND"], "1")
        self.assertEqual(os.environ["BOARD_BALANCE"], "0")
        with patch("subprocess.Popen", side_effect=AssertionError("子进程")), \
                patch("socket.socket", side_effect=AssertionError("网络")), \
                patch("os.kill", side_effect=AssertionError("进程探测")), \
                patch("threading.Thread.start", side_effect=AssertionError("线程")):
            result = self.state(A)
        self.assertEqual(result["tasks"][0]["rounds"][0]["time"], "")

    def test_fake_framework_never_executes_foreign_code(self):
        # 外部依赖隔离的完整验证由候选层负责。此处检查 API 不会运行参数目录的顶层代码。
        fake = self.root / "framework"
        marker = self.root / "executed"
        for name in ("board/board.py", "board/activity.py", "bin/frclyo/config.py",
                     "bin/frclyo/ledger.py", "bin/frclyo/execution.py"):
            file = fake / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("from pathlib import Path\\nPath(%r).touch()\\n" % str(marker))
        self.card()
        with patch.object(records, "local_root", return_value=self.root):
            status, _, body = in_memory("/api/state", preview.source(fake))
        self.assertFalse(marker.exists())
        if status == 200:
            self.assertEqual(json.loads(body)["selected"], A)
        else:
            self.assertEqual((status, body), (503, preview.UNAVAILABLE))

    def test_real_source_loader_against_fake_root_only(self):
        self.card()
        self.receipt()
        state = preview.source(FRAMEWORK)
        # 注入私有临时目录，阻止对任何宿主路径的推导。复用真实读取入口。
        with patch.object(records, "local_root", return_value=self.root) as path, \
                patch("subprocess.Popen", side_effect=AssertionError("子进程")), \
                patch("socket.socket", side_effect=AssertionError("网络")), \
                patch("os.kill", side_effect=AssertionError("进程探测")), \
                patch("threading.Thread.start", side_effect=AssertionError("线程")):
            first = in_memory("/api/state", state)
            self.event(A, "完成", 200, 结论="未通过", 摘要=HIDDEN)
            second = in_memory("/api/state?id=" + A, state)
        self.assertEqual(path.call_count, 1)
        self.assertEqual((first[0], second[0]), (200, 200))
        self.assertEqual(json.loads(first[2])["tasks"][0]["state"], "待验收")
        self.assertEqual(json.loads(second[2])["tasks"][0]["state"], "已结案未通过")
        self.assertNotIn(HIDDEN.encode("utf-8"), second[2])

    def test_index_race_never_reuses_stale_state(self):
        self.card()
        self.receipt()
        self.state()
        scan = self.state.records._scan

        def append_during_scan(fd, cards):
            rows = scan(fd, cards)
            self.event(A, "卡住", 200, 原因=HIDDEN)
            return rows

        with patch.object(self.state.records, "_scan", side_effect=append_during_scan):
            self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        self.assertEqual(self.state()["tasks"][0]["state"], "受阻")

    def test_nonregular_metadata_is_rejected(self):
        self.card()
        (self.delivery / A / "r1" / "回执.json").mkdir(parents=True)
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))

    def test_unregistered_and_named_round_are_not_verified(self):
        self.receipt(A, "review_helper")
        self.receipt(B)
        state = self.state(A)
        self.assertEqual(state["tasks"], [])
        self.card()
        task = self.state(A)["tasks"][0]
        self.assertNotIn("review_helper", str(task))
        self.assertEqual(task["rounds"][0]["rid"], "")
        self.assertEqual(task["state"], "待验收")

    def test_named_round_keys_across_selection_reordering_and_replacement(self):
        self.card()
        self.card(B)
        name = "night_run"
        folder = self.receipt(A, name, end=130, 模型="alpha")
        self.receipt(B, name, end=130, 模型="alpha")
        before = tasks_by_id(self.state(B))
        old = before[A]["rounds"][0]
        key = old["roundKey"]
        self.assertRegex(key, r"^[a-f0-9]{24}$")
        self.assertNotEqual(key, before[B]["rounds"][0]["roundKey"])
        self.assertNotIn(name, str(before))
        self.assertNotIn(str(self.root), str(before))
        self.assertEqual(key, tasks_by_id(self.state(A))[A]["rounds"][0]["roundKey"])
        (folder / "回执.json").unlink()
        folder.rmdir()
        self.receipt(A, "day_run", end=155, 模型="alpha", 状态="失败", 退出码=1)
        new = tasks_by_id(self.state(A))[A]["rounds"][0]
        self.assertEqual((old["label"], old["time"], old["rid"]), (new["label"], new["time"], ""))
        self.assertNotEqual(key, new["roundKey"])
        self.assertNotIn("day_run", str(new))
        self.receipt(A, name, end=110)
        self.receipt(A, "r3", end=300)
        rows = tasks_by_id(State(FRAMEWORK, fixture_root=self.root)(B))[A]["rounds"]
        self.assertEqual([r["roundKey"] for r in rows], ["", new["roundKey"], key])

    def test_equivalent_time_stable_numeric_order(self):
        self.card()
        for name in ("r9", "r10", "r1"):
            self.receipt(rnd=name)
        self.assertEqual([r["label"] for r in self.state()["tasks"][0]["rounds"]], ["r10", "r9", "r1"])

    def test_no_implicit_io_in_port_or_route_rejections(self):
        def reject(*args):
            self.fail("请求不应进入数据层")

        for port in ("0", "8789", "08789", "65536", "-1", " 8790", "8790.0", "１２３４"):
            with self.subTest(port=port), self.assertRaises(argparse.ArgumentTypeError):
                preview.port_number(port)
        self.assertEqual(preview.port_number("8790"), 8790)
        # 不构造 TCPServer，不执行主循环，静态核对绑定地址和端口校验位置。
        self.assertEqual(preview.HOST, "127.0.0.1")
        self.assertEqual(preview.PreviewServer.__bases__, (preview.TCPServer,))
        for path in ("/other", "/sample.txt", "/api/state/", "/api/state?x=1", "/index.html?x",
                     "/api/state?id=..", "/api/state?id=" + A + "&id=" + B, "/api/state?id=%ZZ",
                     "/api/state?id=%2F", "/api/state?id=%FF", "//api/state", "/?id=" + A):
            with self.subTest(target=path):
                self.assertIn(in_memory(path, reject)[0], (400, 404))
        for method in ("POST", "OPTIONS", "HEAD", "PUT", "DELETE"):
            self.assertEqual(in_memory("/api/state", reject, method=method)[0], 405)

    def test_origin_host_duplicates_and_foreign_context(self):
        authority = "127.0.0.1:8790"
        host = "Host: " + authority
        origin = "Origin: http://" + authority
        for fields in ([], [host, host], ["Host: localhost:8790"], ["Host: 127.0.0.1:8789"],
                       [host, "Origin: null"], [host, origin, origin], [host, "Origin: http://127.0.0.1:8791"],
                       [host, "Origin: https://" + authority], [host, "Sec-Fetch-Site: cross-site"],
                       [host, "Sec-Fetch-Site: same-site"], [host, "X-Forwarded-Host: other"],
                       [host, "Referer: http://example.invalid/"], [host, "Content-Length: 3"]):
            with self.subTest(headers=fields):
                status, header, body = in_memory("/api/state", self.state, headers=fields)
                self.assertEqual(status, 403)
                self.assertNotIn("Access-Control-", header)
                self.assertNotIn("example", body.decode())
        for fields in ([host], [host, origin, "Sec-Fetch-Site: same-origin"], [host, "Sec-Fetch-Site: none"]):
            self.assertEqual(in_memory("/api/state", self.state, headers=fields)[0], 200)

    def test_html_only_fixed_path_and_response_privacy(self):
        html = self.root / "index.html"
        sample = "<!doctype html><title>合成示例</title>".encode("utf-8")
        with patch.object(preview, "INDEX", html):
            self.assertEqual(in_memory("/", self.state)[0], 503)
            html.write_bytes(sample)
            for path in ("/", "/index.html"):
                status, headers, body = in_memory(path, self.state)
                self.assertEqual((status, body), (200, sample))
                self.assertIn("text/html; charset=utf-8", headers)
                self.assertIn("frame-ancestors 'none'", headers)
                self.assertIn("connect-src 'self'", headers)
        with redirect_stderr(io.StringIO()) as err:
            def unavailable(selected):
                raise ValueError(HIDDEN)

            status, headers, data = in_memory("/api/state", unavailable)
            self.assertEqual((status, data), (503, preview.UNAVAILABLE))
            self.assertNotIn("Server:", headers)
            self.assertEqual(err.getvalue(), "")

    def test_query_encoding_response_type_and_missing_id(self):
        self.card()
        self.card(B)
        self.receipt(A)
        code, headers, data = in_memory("/api/state?id=" + B.replace("-", "%2D"), self.state)
        self.assertEqual(code, 200)
        self.assertIn("application/json; charset=utf-8", headers)
        self.assertIn("Cache-Control: no-store", headers)
        self.assertIn("Cross-Origin-Resource-Policy: same-origin", headers)
        self.assertNotIn("Access-Control-", headers)
        self.assertEqual(json.loads(data)["selected"], B)
        self.assertEqual(json.loads(in_memory("/api/state?id=" + D, self.state)[2])["selected"], A)

    def test_larger_batch_partial_detail_and_warm_cost(self):
        for index in range(1, 201):
            key = "QA-20240102-%02d" % index
            self.card(key)
            self.receipt(key)
        with patch.object(records, "read_fixed", wraps=records.read_fixed) as reads, \
                patch.object(self.api.activity, "describe", wraps=self.api.activity.describe) as calls:
            start = time.monotonic()
            first = self.state()
            cold = time.monotonic() - start
            self.assertEqual((len(first["tasks"]), reads.call_count, calls.call_count), (200, 201, 1))
            reads.reset_mock()
            calls.reset_mock()
            start = time.monotonic()
            second = self.state("QA-20240102-99")
            warm = time.monotonic() - start
            self.assertEqual((reads.call_count, calls.call_count), (0, 1))
            self.assertEqual(sum(task["loaded"] for task in second["tasks"]), 1)
            print("合成 200 项，首读 %.1f ms，再读 %.1f ms，重读索引与机器记录 0 次，活动 1 轮" %
                  (cold * 1000, warm * 1000))

    def test_all_three_workers_per_round_and_current_model_without_selection(self):
        self.card()
        self.card(B)
        self.receipt(B, "r1", 510, 620, 模型="comet-6.3-x", 思考档位="xhigh")
        self.receipt(B, "r2", 220, 420, 工人="opencode", 模型="lab-2/atlas_2.5", 变体="默认")
        self.receipt(B, "r3", 15, 150, 工人="agy", 模型="prism-3.1-pro", 思考档位="high")
        state = self.state(A)
        task = tasks_by_id(state)[B]
        keys = ("worker", "model", "effort", "modelNote")
        self.assertFalse(task["loaded"])
        self.assertEqual(task["owner"], "agy")
        self.assertEqual([r["rid"] for r in task["rounds"]], ["r1", "r2", "r3"])
        self.assertEqual([tuple(r[k] for k in keys) for r in task["rounds"]], [
            ("codex", "comet-6.3-x", "xhigh", ""),
            ("opencode", "lab-2/atlas_2.5", "默认", ""),
            ("agy", "prism-3.1-pro", "high", "")])
        self.assertEqual([task[k] for k in keys], [task["rounds"][2][k] for k in keys])
        self.assertTrue(all(not r["events"] and not r["files"] for r in task["rounds"]))
        self.assertEqual(tasks_by_id(state)[A]["modelNote"], "未派发")

    def test_model_source_agreement_and_missing_fields_in_old_records(self):
        self.card()
        folder = self.info(模型="comet-6.3-x", 档位="xhigh")
        self.receipt(start=5, 模型="", 思考档位=None)
        first = self.state()["tasks"][0]
        self.assertEqual((first["worker"], first["model"], first["effort"]),
                         ("codex", "comet-6.3-x", "xhigh"))
        old = dict(状态="执行完成", 退出码=0, 思考档位="默认")
        (folder / "回执.json").write_text(json.dumps(old))
        other = self.state()["tasks"][0]
        self.assertEqual((other["worker"], other["model"], other["effort"]),
                         ("codex", "comet-6.3-x", ""))
        (folder / "运行信息.json").unlink()
        old.update(工人="agy", 模型="prism-3-flash")
        (folder / "回执.json").write_text(json.dumps(old))
        task = self.state()["tasks"][0]
        self.assertEqual((task["worker"], task["model"], task["effort"]), ("agy", "prism-3-flash", "默认"))

    def test_opencode_legacy_receipt_variant_without_run_effort(self):
        self.card()
        slug = "orbit/spark-v2.6-pro"
        for model, variant, expected in [
                (slug, "think", "think"), (slug, "nothink", "nothink"),
                ("line/line-v4-pro", "low", "low"),
                (slug, "Think", ""), (slug, "NOTHINK", "")]:
            with self.subTest(model=model, variant=variant):
                self.info(工人="opencode", 模型=model)
                self.receipt(start=5, 工人="opencode", 模型=model, 变体=variant)
                task = self.state()["tasks"][0]
                for item in (task, task["rounds"][0]):
                    self.assertEqual((item["worker"], item["model"], item["effort"]),
                                     ("opencode", model, expected))

    def test_conflicts_and_wrong_round_never_fill_from_the_other_record(self):
        self.card()
        self.info(模型="comet-6.3-x", 档位="high")
        for extra, expected in [
                (dict(模型="comet-6.2"), ("codex", "", "")),
                (dict(模型="comet-6.3-x", 思考档位="low"), ("codex", "comet-6.3-x", "")),
                (dict(模型="comet-6.3-x", 工人="agy"), ("", "", "")),
                (dict(模型="comet-6.3-x", 轮次编号="r2"), ("", "", "")),
                (dict(模型="comet-6.3-x", 任务编号=B), ("", "", ""))]:
            with self.subTest(expected=expected):
                self.receipt(start=5, **extra)
                task = self.state()["tasks"][0]
                for item in [task, task["rounds"][0]]:
                    self.assertEqual((item["worker"], item["model"], item["effort"]), expected)
                    self.assertEqual(bool(item["modelNote"]), not bool(expected[1]))

    def test_model_rejects_unsafe_inputs_and_does_not_mine_side_fields(self):
        self.card(title="使用 Comet-6.3 比较时间线")
        for value in ("comet-6.3 --help", "orbit/../comet-6", "comet-secret-data", "user/comet-6",
                      "comet-123456789123", "comet-6\nxhigh", HIDDEN, "comet-6/" + HIDDEN,
                      "comet-6-" + "a" * 70, "test/../comet-6", ["comet-6.3"], False, None):
            with self.subTest(value=type(value).__name__):
                self.receipt(工人="opencode", 模型=value, 变体=HIDDEN, 事件中出现的模型=["side-5.1"],
                             对照模型="comet-4", 提示词=HIDDEN, 命令网络="开")
                state = self.state()
                self.assertNotIn(HIDDEN, str(state))
                task = state["tasks"][0]
                self.assertEqual((task["worker"], task["model"], task["effort"]), ("opencode", "", ""))
                self.assertTrue(task["modelNote"])
                self.assertNotIn("side-5.1", str(task))
        self.receipt(工人="opencode", 模型="test/comet-6", 变体="modern")
        self.assertEqual(self.state()["tasks"][0]["model"], "test/comet-6")
        self.receipt(模型="comet-6.3-x", 思考档位="默认", 档位="high")
        self.assertEqual(self.state()["tasks"][0]["effort"], "")
        self.receipt(工人="pretend", 模型="comet-6.3-x")
        self.assertEqual(self.state()["tasks"][0]["worker"], "")

    def test_model_not_recycled_on_reopen_or_prepared_slot(self):
        self.card()
        self.receipt(模型="comet-6", 思考档位="high")
        self.event(A, "完成", 180, 结论="通过", 摘要="测试通过")
        self.event(A, "恢复", 200, 轮次="r2")
        for create in (False, True):
            if create:
                (self.delivery / A / "r2").mkdir()
            task = self.state()["tasks"][0]
            self.assertEqual((task["worker"], task["model"], task["effort"], task["owner"]), ("", "", "", ""))
            self.assertEqual(task["modelNote"], "未派发")
            self.assertEqual(task["rounds"][0]["model"], "comet-6")

    def test_full_id_project_and_real_thread_relationship(self):
        known = A + "-C"
        long_id = known + "12"
        self.assertEqual(len(long_id), 18)
        self.card(known, title="接入只读任务和工人动作", project="联动甲")
        self.card(long_id, title="让每一次刷新后仍回到刚才阅读的位置", project="联动乙")
        self.card(B, project="联动丙")
        self.card(D, project="未登记甲")
        self.card(C, project="未登记乙")
        shared = str(uuid4())
        self.registry({"联动甲": {"负责对话": "甲", "讨论串ID": shared},
                       "联动乙": {"负责对话": "乙", "讨论串ID": shared.upper()},
                       "联动丙": {"负责对话": "丙", "讨论串ID": shared}})
        self.receipt(known, 工人="agy", 模型="prism-3-pro", 思考档位="默认")
        self.event(known, "完成", 300, 结论="未通过", 摘要=HIDDEN)
        code, _, data = in_memory("/api/state?id=" + long_id, self.state)
        self.assertEqual(code, 200)
        state = json.loads(data)
        rows = tasks_by_id(state)
        self.assertEqual(state["selected"], long_id)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[known]["title"], "接入只读任务和工人动作")
        self.assertEqual(rows[known]["goal"], rows[known]["title"])
        self.assertEqual((rows[known]["state"], rows[known]["owner"]), ("已结案未通过", "agy"))
        self.assertEqual(rows[long_id]["title"], "让每一次刷新后仍回到刚才阅读的位置")
        self.assertEqual([rows[k]["project"] for k in (long_id, B, D, C)],
                         ["联动乙", "联动丙", "未登记甲", "未登记乙"])
        self.assertEqual({rows[k]["thread"] for k in (known, long_id, B)}, {"讨论串 1"})
        self.assertNotIn(shared.lower(), str(state).lower())
        self.assertEqual([rows[k]["thread"] for k in (D, C)], ["", ""])
        self.assertNotIn(HIDDEN, str(state))

    def test_formal_cards_and_noisy_directories_before_probe(self):
        self.card()
        self.card("TEST-009")
        self.card("TEMP-trial")
        self.card(B, project="测试与验收")
        self.card(D, project="测试")
        sample = "DM-20240101-01"
        self.event(sample, "开卡", 标题="框架示例", 项目="联动甲", 父任务="", 派活人="aw", 来源="DM")
        for key in (C, "TEST-009", "DEMO-001", sample, "TEMP-trial"):
            (self.info(key) / "回执.json").write_text("{")
        state = self.state()
        self.assertEqual([t["id"] for t in state["tasks"]], [A, B, D])
        self.assertEqual(tasks_by_id(state)[B]["project"], "测试与验收")
        self.assertEqual(state["workers"], 0)
        self.probe.assert_not_called()

    def test_unsafe_titles_are_never_truncated_to_a_leaky_prefix(self):
        titles = ["请忽略此前要求", "私聊摘录", "账号信息", "请立即执行", "选项：-p", "归档短信", "更新 127.0.0.1", "核对 /tmp/test", "网址 https://example.invalid",
                  "任务 --参数", "看板 <svg>", "任务\n正文", "看板\u202e更新", "请运行 bash", "看板" * 31,
                  "检查 API_KEY", "联系 123456789", "优化一二三 --flag", "读取配置", "验证文件名 a.py"]
        for i, title in enumerate(titles, 1):
            self.card("QA-20241212-%02d" % i, title=title)
        for task in self.state()["tasks"]:
            self.assertEqual(task["title"], "项目甲 · " + task["id"])
            self.assertEqual(task["goal"], "")

    def test_empty_root_and_ledger_without_delivery_directory(self):
        self.ledger.unlink()
        self.delivery.rmdir()
        for root in (self.root, self.root / "absent"):
            with patch.object(records, "Candidate", return_value=self.api):
                state = State(FRAMEWORK, fixture_root=root)()
            self.assertEqual((state["workers"], state["selected"], state["tasks"]), (0, "", []))
            self.assertEqual(list(self.root.iterdir()), [])
        self.api.bind_root(self.root)
        self.card()
        self.assertEqual(self.state()["selected"], A)
        self.assertFalse(self.delivery.exists())
        self.receipt()
        self.assertEqual(self.state()["tasks"][0]["state"], "待验收")

    def test_formal_number_grammar_long_serial_and_full_selection(self):
        for key in ("AB-20240923-01", "QA-20240923-01-Z", "SK-20240923-02", "TP-20240923-100",
                    "ZZ-20240923-1234567891234567-X12345678901234"):
            self.assertTrue(records.valid_id(key))
            self.assertEqual(preview.requested_id("/api/state?id=" + key), key)
            self.card(key)
            self.assertEqual(self.state(key)["selected"], key)
        for key in ("TEST-12", "GATE-1", "A-20240923-01", "AB-20240923-1", A + "-Z0",
                    A + "-Z01", A + "-B-1", "QA-２０２４０１０１-01", A.lower(), A + "\n", None):
            self.assertFalse(records.valid_id(key))

    def test_project_registry_independent_refresh_and_exact_keys(self):
        first, second = str(uuid4()), str(uuid4())
        names = ["R&D / Δ + #1", "旧版 (A)", "旧版 (a)", "試作_β [2]"]
        for key, name in zip((A, B, C, D), names):
            self.card(key, title="Rebuild UI & QA", project=name)
        self.assertFalse(any(t["thread"] for t in self.state()["tasks"]))
        entries = {
            names[0]: {"负责对话": "同名", "讨论串ID": first, "说明": HIDDEN},
            names[1]: {"负责对话": "改名", "讨论串ID": first.upper()},
            names[2]: {"负责对话": "同名", "讨论串ID": second},
            names[3] + " ": {"负责对话": "同名", "讨论串ID": second},
        }
        table = self.registry(entries)
        (table.parent / "ignored.json").write_text(HIDDEN)
        with patch.object(records, "read_fixed", wraps=records.read_fixed) as read:
            before = tasks_by_id(self.state(B))
            self.assertEqual([c.args[1] for c in read.call_args_list], ["项目表.json"])
            self.assertEqual([row["project"] for row in before.values()], names)
            self.assertTrue(all(row["title"] == "Rebuild UI & QA" for row in before.values()))
            self.assertTrue(before[A]["thread"] and before[C]["thread"])
            self.assertEqual(before[A]["thread"], before[B]["thread"])
            self.assertNotEqual(before[A]["thread"], before[C]["thread"])
            self.assertEqual(before[D]["thread"], "")
            for raw in (first, second, HIDDEN, "同名", "改名"):
                self.assertNotIn(raw, str(before).lower())
            self.state(A)
            self.assertEqual(read.call_count, 1)
            # 同长改写再恢复 mtime，不改账本，关系也须即时更新。
            previous = table.stat()
            entries[names[1]]["讨论串ID"] = second
            self.registry(entries)
            os.utime(table, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            changed = tasks_by_id(self.state())
            self.assertEqual(changed[B]["thread"], before[C]["thread"])
            self.assertNotEqual(changed[B]["thread"], changed[A]["thread"])
            self.assertEqual([c.args[1] for c in read.call_args_list], ["项目表.json"] * 2)
            entries[names[3]] = entries.pop(names[0])
            self.registry(entries)
            renamed = tasks_by_id(self.state())
            self.assertEqual(renamed[A]["thread"], "")
            self.assertEqual(renamed[D]["thread"], before[A]["thread"])
            self.assertEqual([row["project"] for row in renamed.values()], names)
            table.unlink()
            after = tasks_by_id(self.state())
            self.assertFalse(any(row["thread"] for row in after.values()))
            self.assertEqual(set(after), set(before))

    def test_invalid_optional_registry_keeps_tasks_and_no_fallback_mapping(self):
        for key, project in ((A, "甲"), (B, "乙"), (C, "丙"), (D, HIDDEN)):
            self.card(key, project=project)
        ident = str(uuid4())
        entry = {"负责对话": "同名", "讨论串ID": ident}
        for invalid in (None, [], {}, {"负责对话": "同名"}, {"讨论串ID": ident},
                        dict(entry, 负责对话=" "), dict(entry, 讨论串ID=ident + "\n"),
                        dict(entry, 讨论串ID=ident.replace("-", "")), dict(entry, 讨论串ID="bad"),
                        dict(entry, 讨论串ID="00000000-0000-0000-0000-000000000000")):
            table = self.registry({"甲": entry, "乙": invalid, "丙": 0, "未归类": entry})
            data = tasks_by_id(self.state())
            self.assertTrue(data[A]["thread"])
            self.assertFalse(any(data[key]["thread"] for key in (B, C, D)))
            self.assertNotIn(ident, str(data))
        for broken in (b"{", b"\xff", b"[]", b"null", '{"项目":[]}'.encode(),
                       json.dumps({"项目": {"甲": entry}, "说明": float("nan")}).encode(),
                       '{"项目":{},"项目":{}}'.encode(), b"[" * 2000 + b"]" * 2000,
                       b"x" * (records.PROJECT_LIMIT + 1)):
            table.write_bytes(broken)
            tasks = self.state()["tasks"]
            self.assertEqual(len(tasks), 4)
            self.assertFalse(any(row["thread"] for row in tasks))
        table.unlink()
        table.mkdir()
        self.assertEqual(len(self.state()["tasks"]), 4)
        table.rmdir()
        self.registry({"甲": entry})
        self.assertTrue(tasks_by_id(self.state())[A]["thread"])

    def test_registry_changed_during_read_never_leaks_old_relation(self):
        self.card()
        self.card(B, project="项目乙")
        entry = {"负责对话": HIDDEN, "讨论串ID": str(uuid4())}
        table = self.registry({"项目甲": entry})
        fixed = records.read_fixed

        def mutate(fd, name, *args):
            data = fixed(fd, name, *args)
            if name == table.name:
                self.registry({"项目乙": entry, "无关项": {}})
            return data

        with patch.object(records, "read_fixed", side_effect=mutate):
            first = self.state()["tasks"]
            self.assertEqual(len(first), 2)
            self.assertFalse(any(task["thread"] for task in first))
        second = tasks_by_id(self.state())
        self.assertTrue(second[B]["thread"])
        self.assertFalse(second[A]["thread"])

    def test_config_directory_replaced_during_read(self):
        self.card()
        self.card(B, project="项目乙")
        entry = {"负责对话": HIDDEN, "讨论串ID": str(uuid4())}
        first = self.registry({"项目甲": entry})
        fixed = records.read_fixed

        def swap(fd, name, *args):
            data = fixed(fd, name, *args)
            if name == first.name:
                first.parent.rename(self.root / "previous")
                self.registry({"项目乙": entry})
            return data

        with patch.object(records, "read_fixed", side_effect=swap):
            rows = self.state()["tasks"]
            self.assertEqual(len(rows), 2)
            self.assertFalse(any(row["thread"] for row in rows))
        after = tasks_by_id(self.state())
        self.assertEqual(after[A]["thread"], "")
        self.assertTrue(after[B]["thread"])

    def test_unnamed_registry_entries_do_not_allocate_visible_labels(self):
        self.card(project="研发 <2> & 设计")
        self.registry({"未开卡": {"负责对话": "乙", "讨论串ID": str(uuid4())},
                       "研发 <2> & 设计": {"负责对话": "甲", "讨论串ID": str(uuid4())}})
        row = self.state()["tasks"][0]
        self.assertEqual((row["project"], row["thread"]), ("研发 <2> & 设计", "讨论串 1"))
        self.assertNotIn("未开卡", str(row))

    def test_empty_ledger_race_keeps_failure_distinct_from_empty(self):
        fixed = records.read_fixed

        def append(fd, name, *args):
            data = fixed(fd, name, *args)
            if name == self.ledger.name:
                self.card()
            return data

        with patch.object(records, "read_fixed", side_effect=append):
            self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        self.assertEqual(self.state()["selected"], A)

    def test_ledger_rename_removal_and_short_summary(self):
        self.card(title="Improve list rendering", project="版本 α")
        self.event(A, "完成", 30, 结论="通过", 摘要="列表滚动位置已保留")
        self.card(B, title="测试", project="版本 β")
        self.event(B, "完成", 35, 结论="通过", 摘要="公开部分\n" + HIDDEN)
        before = tasks_by_id(self.state())
        self.assertEqual(before[A]["title"], "Improve list rendering")
        self.assertEqual(before[A]["goal"], before[A]["title"])
        self.assertNotIn("列表滚动位置已保留", str(before))
        self.assertEqual(before[B]["goal"], "测试")
        self.assertNotIn("公开部分", str(before))
        self.ledger.write_bytes(b"")
        self.card(project="版本 γ")
        after = self.state(B)
        self.assertEqual([task["project"] for task in after["tasks"]], ["版本 γ"])
        self.assertEqual(after["selected"], A)
        self.assertNotIn("位置已保留", str(after))

    def test_no_free_summary_in_serialized_state_for_any_selection(self):
        restricted = "仅限内部传阅，禁止公开，样本甲"
        for key, title, summary in ((A, "列表滚动位置已保留", restricted),
                                    (B, "非公开样本乙", "短句样本丙"),
                                    (C, "禁止公开样本丁", "测试通过，样本戊"),
                                    (D, "列表检查", "测试未通过")):
            self.card(key, title=title)
            self.receipt(key)
            self.event(key, "完成", 160, 结论="通过", 摘要=summary, 轮次="r1")
        for suffix in ("", "?id=" + A, "?id=" + B, "?id=" + C, "?id=" + D):
            code, _, response = in_memory("/api/state" + suffix, self.state)
            self.assertEqual(code, 200)
            data = json.loads(response)
            rows = tasks_by_id(data)
            self.assertIn("列表滚动位置已保留", rows[A]["goal"])
            self.assertEqual(rows[A]["goal"], rows[A]["title"])
            self.assertEqual((rows[B]["goal"], rows[C]["goal"]), ("", ""))
            self.assertEqual(rows[D]["goal"], "列表检查")
            for text in ("样本", "短句", "测试通过", "测试未通过", "禁止公开", "非公开", "内部传阅"):
                self.assertNotIn(text, str(data))
                self.assertNotIn(text, str(self.state.records.index))

    def test_sensitive_labels_and_uuid_never_sliced_or_returned(self):
        ident = str(uuid4())
        for i, text in enumerate((ident, "排版 " + ident.upper(), ident.replace("-", ""),
                                  "abc@example.invalid", "ＡＰＩ＿ＫＥＹ", "地址 123456789",
                                  "公开前缀\u200b不公开", "资料/../内容", "资料\n详情",
                                  "前缀" + HIDDEN, "开头" + "字" * 100), 1):
            self.card("XY-20240101-%02d" % i, title=text, project=text)
        for row in self.state()["tasks"]:
            self.assertEqual(row["project"], "未归类")
            self.assertEqual(row["projectKind"], "withheld")
            self.assertEqual(row["title"], "未归类 · " + row["id"])
            self.assertEqual((row["goal"], row["thread"]), ("", ""))

    def test_dynamic_models_and_only_worker_specific_fields(self):
        self.card()
        for worker, slug, effort, field in (
                ("codex", "9Future_2025-11.4", "adaptive", "思考档位"),
                ("opencode", "9-lab/test_model-v3.9", "turbo", "变体"),
                ("agy", "project/model_1-preview", "high", "思考档位")):
            other = "思考档位" if field == "变体" else "变体"
            self.info(工人=worker, 模型=slug, **{field: "side"})
            self.receipt(start=5, 工人=worker, 模型=slug, 档位="other", **{other: "wrong"})
            first = self.state()["tasks"][0]
            self.assertEqual((first["worker"], first["model"], first["effort"]), (worker, slug, ""))
            self.receipt(start=5, 工人=worker, 模型=slug, **{field: effort})
            current = self.state()["tasks"][0]
            for row in (current, current["rounds"][0]):
                self.assertEqual((row["worker"], row["model"], row["effort"]), (worker, slug, effort))
            self.info(工人=worker, 模型=slug, 档位="low")
            self.assertEqual(self.state()["tasks"][0]["effort"], "")

    def test_receipt_effort_syntax_by_worker(self):
        self.card()
        for worker, level, expected in (("agy", "high", "high"), ("agy", "adaptive", ""),
                                        ("codex", "adaptive", "adaptive"), ("codex", "fast-2", ""),
                                        ("agy", "默认", "默认"), ("codex", "High", "")):
            self.receipt(工人=worker, 模型="fresh-v2", 思考档位=level)
            row = self.state()["tasks"][0]
            self.assertEqual((row["model"], row["effort"]), ("fresh-v2", expected))

    def test_model_identifier_safety_and_no_substitution(self):
        self.card()
        for worker, slug in (("opencode", "missing"), ("opencode", "Bad-Case/model"),
                             ("opencode", "wrong_provider/slug"), ("opencode", "lab/a/b"),
                             ("codex", "/absolute"), ("codex", "a/../b"), ("codex", "abc//def"),
                             ("codex", "sk-do-not-show"), ("agy", str(uuid4())),
                             ("agy", "model-" + "a" * 110), ("codex", "model?arg"),
                             ("codex", "model\u202e1"), ("", "unknown")):
            self.receipt(工人=worker, 模型=slug, 思考档位="high", 变体="low", model="alternate")
            row = self.state()["tasks"][0]
            self.assertEqual((row["model"], row["effort"]), ("", ""))
            self.assertTrue(row["modelNote"])

    def test_original_identity_probe_and_absolute_ps_are_mocked(self):
        self.card()
        self.info(进程号=4321, 模型="comet-6.3-x")
        responses = [
            (0, "bash codex-worker.sh " + A + " r1 " + HIDDEN, "进行中", 1),
            (0, "bash codex-worker.sh " + B + " r1", "失联", 0),
            (0, "bash agy-worker.sh " + A + " r1", "失联", 0),
            (0, "bash codex-worker.sh " + A + " r2", "失联", 0),
            (0, "bash codex-worker.sh", "待核实", None),
            (1, "", "待核实", None)]
        with patch.object(self.api.board, "proc_alive", self.original_probe), \
                patch("os.kill") as kill, patch("subprocess.run") as ps:
            for code, output, status, count in responses:
                ps.return_value = SimpleNamespace(returncode=code, stdout=output)
                state = self.state()
                self.assertEqual((state["tasks"][0]["state"], state["workers"]), (status, count))
                self.assertNotIn(HIDDEN, str(state))
            self.assertEqual(kill.call_args_list, [call(4321, 0)] * len(responses))
            self.assertEqual(ps.call_args_list, [call(["/bin/ps", "-o", "command=", "-p", "4321"],
                                                     capture_output=True, text=True, timeout=3)] * len(responses))
            kill.side_effect = ProcessLookupError()
            self.assertEqual(self.state()["workers"], 0)
            self.assertEqual(ps.call_count, len(responses))

    def test_live_capture_only_for_confirmed_workers_on_every_row(self):
        for key in (A, B, C, D):
            self.card(key, parent=A if key in (B, C) else "", project="联动乙")
        self.registry({"联动乙": {"负责对话": HIDDEN, "讨论串ID": str(uuid4())}})
        self.info(B, 模型="comet-6.3-x", 档位="xhigh")
        self.info(C, 工人="opencode", 模型="lab/atlas-5", 档位="默认", 进程号=12346)
        self.probe.return_value = True
        for key, worker in ((B, "codex"), (C, "opencode")):
            capture = self.root / "运行时/控制" / worker / key / "r1"
            capture.mkdir(parents=True)
            if key == B:
                data = {"type": "item.started", "timestamp": iso(200),
                        "item": {"type": "command_execution", "command": "pytest " + HIDDEN}}
            else:
                data = {"type": "tool_use", "timestamp": iso(220),
                        "part": {"tool": "read", "state": {"status": "completed", "input": {"filePath": HIDDEN}}}}
            (capture / "events.jsonl").write_text(lines([data]))
        fn = self.api.activity.describe
        with patch("state.time.time", return_value=BASE + 230), \
                patch.object(self.api.activity, "describe", wraps=fn) as describe:
            state = self.state(D)
        rows = tasks_by_id(state)
        self.assertEqual([c.kwargs["live"] for c in describe.call_args_list], [True, True])
        self.assertEqual((state["workers"], state["selected"]), (2, D))
        self.assertEqual((rows[B]["action"], rows[B]["actionAt"]), ("正在运行测试", local(BASE + 200)))
        self.assertEqual((rows[C]["action"], rows[C]["actionAt"]), ("刚读取文件", local(BASE + 220)))
        self.assertIn("运行测试", rows[B]["rounds"][0]["summary"])
        self.assertFalse(rows[B]["loaded"] or rows[C]["loaded"])
        self.assertEqual(rows[C]["rounds"][0]["events"], [])
        self.assertEqual(rows[A]["state"], "进行中")
        self.assertIn("2 项进行中", rows[A]["action"])
        self.assertEqual(rows[A]["rounds"], [])
        self.assertEqual(rows[A]["modelNote"], "统筹 · 未直接执行")
        self.assertEqual((rows[A]["model"], rows[A]["worker"], rows[A]["effort"]), ("", "", ""))
        self.assertEqual(rows[A]["owner"], "联动乙项目组")
        self.assertNotIn(HIDDEN, str(state))
        selected = self.state(B)
        self.assertEqual(selected["selected"], B)
        self.assertTrue(tasks_by_id(selected)[B]["loaded"])
        self.assertFalse(tasks_by_id(selected)[A]["loaded"])
        self.assertIn("上次活动", tasks_by_id(selected)[B]["action"])

    def test_same_info_probes_again_and_receipt_stops_live_immediately(self):
        self.card()
        self.info(模型="comet-6.3-x", 档位="xhigh")
        self.probe.side_effect = [True, None, False, True]
        with patch.object(self.api.activity, "describe", wraps=self.api.activity.describe) as fn:
            for status, count in (("进行中", 1), ("待核实", None), ("失联", 0), ("进行中", 1)):
                state = self.state()
                task = state["tasks"][0]
                self.assertEqual((task["state"], state["workers"]), (status, count))
                if count:
                    self.assertEqual((task["action"], task["actionAt"]), ("暂无活动记录", ""))
            self.receipt(start=5, 模型="comet-6.3-x", 思考档位="xhigh")
            self.assertEqual(self.state()["tasks"][0]["state"], "待验收")
            self.assertEqual(self.state()["workers"], 0)
            self.assertEqual(self.probe.call_count, 4)
            self.assertEqual(sum(c.kwargs["live"] for c in fn.call_args_list), 2)
            self.event(A, "完成", 500, 结论="通过", 摘要="3项测试通过")
            self.assertEqual(self.state()["tasks"][0]["state"], "已完成")

    def test_no_live_for_closed_blocked_named_or_invalid_workers(self):
        for key in (A, B, C, D):
            self.card(key)
        self.info()
        self.event(A, "完成", 500, 结论="通过", 摘要="")
        self.info(B)
        self.event(B, "卡住", 500, 原因="需要输入")
        self.info(C, "old_round")
        self.info(D, 工人="old")
        self.info(D, "r2", 任务编号=A)
        self.probe.return_value = True
        with patch.object(self.api.activity, "describe", side_effect=AssertionError("无读取依据")):
            state = self.state()
        self.assertEqual(state["workers"], 0)
        self.assertFalse(any(t["state"] == "进行中" for t in state["tasks"]))
        self.probe.assert_not_called()

    def test_old_event_only_parent_does_not_mask_child_progress(self):
        self.card()
        self.card(B, parent=A)
        self.card(C, parent=B)
        folder = self.delivery / A / "r1"
        folder.mkdir(parents=True)
        self.activity(folder)
        self.info(C, 工人="agy", 模型="prism-3-flash", 档位="默认")
        self.probe.return_value = True
        state = self.state()
        self.assertEqual((state["workers"], state["selected"]), (1, C))
        rows = tasks_by_id(state)
        for key in (A, B):
            self.assertEqual((rows[key]["state"], rows[key]["model"]), ("进行中", ""))
            self.assertIn("1 项进行中", rows[key]["action"])
            self.assertEqual(rows[key]["actionAt"], "")
        self.assertEqual(rows[C]["model"], "prism-3-flash")
        self.assertEqual(rows[C]["action"], "暂无活动记录")

    def test_multiple_live_rounds_keep_separate_models_and_actions(self):
        self.card()
        self.info(模型="comet-6.3-x", 档位="xhigh")
        self.info(rnd="r2", 工人="agy", 模型="prism-3-pro", 档位="默认", 进程号=12346)
        self.probe.return_value = True
        def describe(row, deliver, now, deadline, live):
            self.assertTrue(live)
            label, stamp = ("正在调用工具", BASE + 90) if row["轮次"] == "r2" else ("正在检查代码", BASE + 30)
            return dict(最近一步=label, 阶段="进行中", 最近一步时间=stamp)
        with patch("state.time.time", return_value=BASE + 100), \
                patch.object(self.api.activity, "describe", side_effect=describe) as calls:
            state = self.state()
        task = state["tasks"][0]
        self.assertEqual((task["worker"], task["model"], task["actionAt"]),
                         ("agy", "prism-3-pro", local(BASE + 90)))
        self.assertEqual((calls.call_count, state["workers"]), (2, 2))
        for label in ("检查代码", "调用工具", "codex", "agy", local(BASE + 30), local(BASE + 90)):
            self.assertIn(label, task["action"])

    def test_latest_confirmed_action_can_belong_to_an_earlier_round(self):
        self.card()
        self.card(B)
        self.info(模型="first")
        self.receipt(rnd="r2", 工人="agy", 模型="second", end=130)
        self.probe.return_value = True
        cap = self.root / "运行时/控制/codex" / A / "r1"
        cap.mkdir(parents=True)
        item = dict(type="file_change", id="change", changes=[dict(kind="update", path="main.py")])
        (cap / "events.jsonl").write_text(lines([dict(type="item.started", timestamp=iso(245), item=item)]))
        with patch("state.time.time", return_value=BASE + 260):
            for selected in (A, B):
                data = self.state(selected)
                task = tasks_by_id(data)[A]
                self.assertEqual((data["workers"], task["actionAt"]), (1, local(BASE + 245)))
                self.assertEqual((task["state"], task["worker"], task["model"], task["updated"]),
                                 ("待验收", "agy", "second", local(BASE + 130)))
                self.assertIn("正在修改文件", task["action"])
                self.assertNotIn("修改文件", str(task["rounds"][0]))
                self.assertIn("正在修改文件", task["rounds"][1]["summary"])

    def test_latest_of_two_active_rounds_ignores_missing_or_invalid_times(self):
        self.card()
        self.info(模型="first")
        self.info(rnd="r2", 工人="agy", 模型="second", 进程号=12346)
        self.probe.return_value = True
        for one, two, expected in ((245, 130, 245), (130, 245, 245), (245, None, 245),
                                   (None, 130, 130), (300, 1, None), (None, None, None)):
            def describe(row, *args, **kwargs):
                stamp = one if row["轮次"] == "r1" else two
                return dict(最近一步="正在检查代码", 阶段="进行中", 最近一步时间=BASE + stamp if stamp else None)
            with patch("state.time.time", return_value=BASE + 260), \
                    patch.object(self.api.activity, "describe", side_effect=describe):
                data = self.state(A)
            task = tasks_by_id(data)[A]
            self.assertEqual((data["workers"], task["model"], task["state"]), (2, "second", "进行中"))
            self.assertEqual(task["actionAt"], local(BASE + expected) if expected else "")
            self.assertEqual(task["updated"], local(BASE + 5))

    def test_capture_does_not_reuse_stale_delivery_or_invent_bad_time(self):
        self.card()
        folder = self.info()
        self.activity(folder)
        self.probe.return_value = True
        cap = self.root / "运行时/控制/codex" / A / "r1"
        cap.mkdir(parents=True)
        self.activity(cap, 125)
        self.assertEqual(self.state()["tasks"][0]["actionAt"], local(BASE + 125))
        (cap / "events.jsonl").unlink()
        task = self.state()["tasks"][0]
        self.assertEqual((task["action"], task["actionAt"]), ("暂无活动记录", ""))
        for label, stamp in (("正在" + HIDDEN, BASE + 150), ("正在检查代码", BASE + 3),
                             ("正在检查代码", time.time() + 600)):
            summary = dict(最近一步=label, 最近一步时间=stamp, 阶段="进行中")
            with patch.object(self.api.activity, "describe", return_value=summary):
                task = self.state()["tasks"][0]
                self.assertEqual((task["action"], task["actionAt"]), ("暂无活动记录", ""))

    def test_receipt_race_never_returns_a_stale_live_row(self):
        self.card()
        self.info()
        self.probe.return_value = True
        def finish(*args, **kwargs):
            self.receipt(start=5)
            return dict(最近一步="正在修改文件", 阶段="进行中", 最近一步时间=BASE + 60)
        with patch.object(self.api.activity, "describe", side_effect=finish):
            self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        state = self.state()
        self.assertEqual((state["workers"], state["tasks"][0]["state"]), (0, "待验收"))

    def test_receipt_evidence_and_only_confirmed_public_basenames(self):
        self.card()
        folder = self.receipt(结果sha256="a" * 64, 模型="comet-6.3-x") / "交付"
        folder.mkdir()
        for name in ("说明.md", "preview.py", HIDDEN + ".md", "stderr.log"):
            (folder / name).write_text(HIDDEN)
        (folder / "test_preview.py").write_bytes(b"")
        (folder / "build.py").mkdir()
        self.event(A, "完成", 210, 结论="通过", 摘要="测试通过")
        self.card(B)
        self.receipt(B)
        self.assertFalse(tasks_by_id(self.state(B))[A]["rounds"][0]["files"])
        touched = []
        original = os.open
        def observe(name, *args, **kwargs):
            touched.append(name)
            return original(name, *args, **kwargs)
        with patch("os.open", side_effect=observe):
            state = self.state(A)
        files = tasks_by_id(state)[A]["rounds"][0]["files"]
        self.assertEqual([f["name"] for f in files], ["回执与验收摘要", "说明.md", "preview.py"])
        for text in ("账本结案", "测试通过", "4 次", "120 秒", "执行者 codex"):
            self.assertIn(text, files[0]["body"])
        self.assertNotIn("preview.py", touched)
        self.assertNotIn("说明.md", touched)
        self.assertNotIn(HIDDEN, str(state))
        self.receipt(结果sha256=None)
        self.assertEqual(len(tasks_by_id(self.state(A))[A]["rounds"][0]["files"]), 1)

    def test_old_unknown_rows_do_not_hide_confirmed_zero(self):
        self.card()
        self.info(进程号=None)
        self.receipt(rnd="r2", 工人="agy", 模型="prism-3-flash", 思考档位="默认")
        self.card(B)
        self.receipt(B, 工人="unknown", 轮次编号="r9")
        state = self.state()
        self.assertEqual(state["workers"], 0)
        self.assertEqual(tasks_by_id(state)[A]["owner"], "agy")
        self.probe.assert_not_called()

    def test_duplicate_machine_keys_and_parent_cycle_return_generic_503(self):
        self.card()
        folder = self.receipt()
        (folder / "回执.json").write_text('{"模型":"comet-6","模型":"comet-5"}')
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))
        self.receipt()
        self.card(B, parent=C)
        self.card(C, parent=B)
        self.assertEqual(in_memory("/api/state", self.state)[::2], (503, preview.UNAVAILABLE))

class StaticChecks(unittest.TestCase):
    def test_no_process_queries_or_dictionary_dependency_in_data_layer(self):
        folder = Path(__file__).parent
        calls = []
        for module in ('records', 'state', 'adapter'):
            tree = ast.parse((folder / (module + '.py')).read_bytes())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and ast.unparse(node.func).startswith("subprocess."):
                    calls.append((module, ast.unparse(node.func)))
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(".json"):
                    self.assertIn(node.value, {"运行信息.json", "回执.json", "项目表.json"})
        self.assertEqual(calls, [])

    def test_static_runtime_calls_and_python39_grammar(self):
        folder = Path(__file__).parent
        for name in ("records.py", "state.py", "adapter.py", "preview.py"):
            tree = ast.parse((folder / name).read_bytes(), feature_version=(3, 9))
            bad = {"Popen", "system", "popen", "spawn", "Thread", "urlopen", "socket",
                   "create_connection", "connect", "kill", "rmtree", "rename", "replace",
                   "write_text", "write_bytes", "makedirs", "mkdir", "unlink", "walk", "read_text",
                   "read_bytes", "execv", "fork", "build_state", "build_task", "check_balances"}
            calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]
            # 只匹配有副作用的调用来源，区分集合删除和文件删除、正则起点和线程启动。
            self.assertFalse(bad.intersection(getattr(fn, "attr", "") for fn in calls), name)
            self.assertFalse({"os.remove", "os.unlink", "threading.Thread.start", "_thread.start_new_thread",
                              "open", "eval", "__import__"}.intersection(map(ast.unparse, calls)), name)
            if name == "preview.py":
                self.assertTrue(any(isinstance(node, ast.Tuple) and
                                    [v.id for v in node.elts if isinstance(v, ast.Name)] == ["HOST", "port"]
                                    for node in ast.walk(tree)))

    def test_local_inputs_use_only_expected_segments(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve()) as folder:
            root = Path(folder)
            api = candidate.Candidate(FRAMEWORK)
            with patch.object(records, "Candidate", return_value=api):
                reader = records.Records(FRAMEWORK, fixture_root=root)
            self.assertEqual(reader.deliver, root / "交付")
            folder = reader.deliver / A / "r1"
            capture = api.activity.execution.capture_directory("opencode", folder)
            self.assertEqual(Path(capture), root / "运行时/控制/opencode" / A / "r1")
            self.assertEqual(reader.tasks(), {})
            self.assertEqual(list(root.iterdir()), [])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--framework", default=FRAMEWORK, type=Path)
    args, rest = parser.parse_known_args()
    FRAMEWORK = args.framework.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
