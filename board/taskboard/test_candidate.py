"""只读计算自测。输入均在内存中，不依赖网页、工作区或其他看板。"""
import json
import time
import unittest

from candidate import Candidate


class CalculationTests(unittest.TestCase):
    def setUp(self):
        self.api = Candidate()
        self.board = self.api.board
        self.activity = self.api.activity

    def test_resume_boundary(self):
        boundary = "2000-01-01T00:00:00Z"
        stamp = self.board.parse_iso(boundary)
        events = [
            dict(动作="备注", 内容="回执例外：", 轮次清单=["r20"]),
            dict(动作="完成"),
            dict(动作="恢复", 时间=boundary, 轮次="r9"),
        ]
        old = dict(轮次="r20", 状态="done", _实录开始=stamp + 20)
        tie = dict(轮次="r10", 状态="done", _实录开始=stamp, _记录结束=stamp)
        self.assertIsNone(self.board.current_round([old, tie], events))
        anchor = dict(轮次="r9", 状态="准备中", 开始=None)
        rows = [old, tie, anchor]
        self.assertIs(self.board.current_round(rows, events), anchor)
        tie["_记录结束"] += 1
        self.assertIs(self.board.current_round(rows, events), tie)

    def test_closure_rejects_unverified_sources(self):
        def entry(action, sec, **fields):
            return dict(任务="t", 动作=action, 时间="2000-01-01T00:00:%02dZ" % sec, **fields)

        opening = entry("开卡", 2, 标题="", 项目="", 来源="", 派活人="", 父任务="")
        close = entry("完成", 9, 结论="通过", 摘要="", 轮次="night")
        cards = self.api.cards(b"".join(json.dumps(e).encode() + b"\n" for e in (opening, close)))
        receipt = dict(任务编号="t", 轮次编号="night", 状态="执行完成", 退出码=0,
                       开始=entry("", 3)["时间"], 结束=entry("", 8)["时间"])
        perf = {("t", "night"): {"通过验收": False}}

        def merge(rec, info=None):
            row = self.api.round("t", "night", "night", info, rec)
            return self.api.merge(cards, [row], perf)["t"]

        for changes in (dict(轮次编号="day"), dict(任务编号="other"), dict(退出码=1),
                        dict(退出码=False), dict(开始=None), dict(结束=None),
                        dict(开始=entry("", 1)["时间"]), dict(结束=entry("", 10)["时间"])):
            with self.subTest(changes=changes):
                task = merge(dict(receipt, **changes))
                self.assertIsNone(task["_结案轮"])
                self.assertEqual(task["轮次"][0]["验收"], "未通过")
                self.assertEqual(self.board.task_status(task), ("通过", "ok"))
        self.assertIsNone(merge(None)["_结案轮"])
        self.assertIsNone(merge(None, dict(进程号=1, 开始=receipt["开始"]))["_结案轮"])
        task = merge(receipt)
        self.assertIs(task["_结案轮"], task["轮次"][0])
        self.assertIs(task["_当前"], task["_结案轮"])
        self.assertEqual(task["_结案轮"]["验收"], "通过")
        self.assertIsNone(merge(None)["_结案轮"])

    def test_closure_excludes_previous_cycle_names_and_same_second_ties(self):
        start = "2000-01-01T00:00:00Z"
        boundary = "2000-01-01T00:00:05Z"
        finish = "2000-01-01T00:00:10Z"
        events = [
            dict(动作="开卡", 时间=start, 标题="", 项目="", 来源="", 派活人="", 父任务=""),
            dict(动作="备注", 时间=start, 内容="回执例外：", 轮次清单=["r20"]),
            dict(动作="完成", 时间=start, 结论="通过", 摘要=""),
            dict(动作="恢复", 时间=boundary, 轮次="r2"),
            dict(动作="完成", 时间=finish, 结论="未通过", 摘要=""),
        ]
        cards = self.api.cards(b"".join(json.dumps(dict(e, 任务="t")).encode() + b"\n" for e in events))

        def row(name, end):
            rec = dict(状态="执行完成", 开始=boundary, 结束=end)
            return self.api.round("t", name, name, None, rec)

        rows = [row("r20", finish), row("r3", boundary)]
        self.assertIsNone(self.api.merge(cards, rows, {})["t"]["_结案轮"])
        task = self.api.merge(cards, rows + [row("r2", boundary)], {})["t"]
        self.assertIs(task["_结案轮"], task["轮次"][0])
        self.assertEqual([r["验收"] for r in task["轮次"]], ["未通过", None, None])
        self.assertIsNone(self.api.merge({}, rows, {})["t"]["_结案轮"])

    def test_terminal_and_block_precedence(self):
        card = dict(数据源="账本", 状态="ready")
        row = dict(状态="running", _待核进程=True)
        task = dict(看板=card, 轮次=[row])
        self.assertEqual(self.board.task_status(task), ("待核实", "wait"))
        card.update(状态="blocked")
        self.assertEqual(self.board.task_status(task), ("卡住", "bad"))
        card.update(状态="dropped")
        self.assertEqual(self.board.task_status(task), ("已放弃", "gray"))
        card.update(状态="done", 结论="通过")
        self.assertEqual(self.board.task_status(task), ("通过", "ok"))

    def parse(self, worker, *rows):
        data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        result, _ = self.activity._parse(worker, data, 0, None, {}, False, 100, time.monotonic() + 1)
        return result

    def test_late_start_cannot_reopen_a_failed_action(self):
        item = dict(type="command_execution", command="pytest", id="a")
        start = dict(type="item.started", timestamp=1, item=item)
        end = dict(type="item.completed", timestamp=2, item=dict(item, exit_code=1))
        self.assertEqual(self.parse("codex", start, end, start), ("运行测试", "失败", 2, 1))
        self.assertEqual(self.parse("codex", start, dict(type="turn.completed")).phase, "历史")

    def test_file_change_pair_needs_evidence(self):
        item = dict(type="file_change", id="a")
        failed = dict(type="item.failed", timestamp=3, item=item)
        self.assertEqual(self.parse("codex", failed).steps, 0)
        command = dict(type="item.started", item=dict(type="command_execution", id="a", command="ls"))
        self.assertEqual(self.parse("codex", command, failed).action, "查看目录")
        change = dict(type="item.started", item=dict(item, changes=[dict(path="unknown")]))
        self.assertEqual(self.parse("codex", change, failed), ("尝试修改文件", "失败", 3, 1))

    def test_extension_identity_and_tool_exit(self):
        part = dict(tool="extension", state=dict(status="completed"))
        anonymous = dict(type="tool_use", part=part)
        keyed = dict(type="tool_use", part=dict(part, callID="a"))
        self.assertIsNone(self.parse("opencode", anonymous, anonymous).steps)
        self.assertEqual(self.parse("opencode", keyed, keyed).steps, 1)
        state = dict(status="completed", input=dict(command="pytest"), metadata=dict(exit=1),
                     time=dict(end=2))
        row = dict(type="tool_use", part=dict(tool="bash", state=state))
        self.assertEqual(self.parse("opencode", row), ("运行测试", "失败", 2, 1))

    def test_tool_step_pairing_and_time(self):
        def step(state, stamp):
            return dict(event="step_update", timestamp=stamp,
                        step_update=dict(step_type="tool", step_index=1, state=state))
        self.assertEqual(self.parse("agy", step("ACTIVE", 1), step("DONE", 2)),
                         ("调用工具", "完成", 2, 1))
        for stamp in (False, -1, 101, "bad"):
            self.assertIsNone(self.parse("agy", step("ACTIVE", stamp)).at)


if __name__ == "__main__":
    unittest.main()
