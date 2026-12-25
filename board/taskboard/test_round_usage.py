"""轮次用量离线回归。仅在私有临时目录写合成账本和机器记录。"""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import records
from state import State


A, B = "QA-20000101-01", "QA-20000101-02"
LIMIT = 2**53 - 1
HIDDEN = "不得外显的合成内容"
INCLUDED = dict(input_tokens=19, output_tokens=8, cached_input_tokens=11, reasoning_output_tokens=5)
SEPARATE = dict(input=13, output=6, reasoning=3, cached_input_tokens=30, cache_write_input_tokens=7)


class RoundUsage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = State(Path(__file__).resolve().parents[2], fixture_root=self.root)
        self.card(A)

    def card(self, task):
        row = dict(任务=task, 动作="开卡", 时间="2000-01-01T00:00:00Z", 来源="QA",
                   标题="核对用量", 项目="", 派活人="", 父任务="")
        with (self.root / "账本.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def receipt(self, raw, task=A, name="r1", **extra):
        path = self.root / "交付" / task / name / "回执.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = dict(任务编号=task, 轮次编号=name, 工人="codex", 模型="sample-1",
                   状态="执行完成", 退出码=0, 用量=raw)
        row.update(extra)
        path.write_text(json.dumps(row), encoding="utf-8")
        return path

    def rows(self, selected=A):
        snapshot = self.state(selected)
        self.assertEqual(snapshot["selected"], selected)
        self.assertNotIn(HIDDEN, json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
        result = {}
        for task in snapshot["tasks"]:
            self.assertNotIn("usage", task)
            self.assertEqual(task["loaded"], task["id"] == selected)
            for row in task["rounds"]:
                result[task["id"], row["rid"] or row["roundKey"]] = row
        return result

    def usage(self):
        return self.rows()[A, "r1"].get("usage")

    def test_included_cache_and_reasoning(self):
        for worker, included in (("codex", True), ("agy", None)):
            with self.subTest(worker=worker):
                self.receipt(dict(INCLUDED, 备注=HIDDEN), 工人=worker, 状态="失败", 退出码=1, 错误=[HIDDEN])
                row = self.rows()[A, "r1"]
                self.assertEqual((row["worker"], row["model"]), (worker, "sample-1"))
                self.assertEqual(row["usage"], dict(total=27, input=19, output=8, cacheRead=11,
                                                    cacheWrite=None, reasoning=5, cacheIncluded=included))
                self.assertIs(row["usage"]["cacheIncluded"], included)
                self.assertNotIn(HIDDEN, repr(self.state.records.rounds))

    def test_agy_independent_cache_and_reasoning(self):
        self.receipt(dict(input_tokens=3, output_tokens=2, cached_input_tokens=11,
                          reasoning_output_tokens=7), 工人="agy")
        self.assertEqual(self.usage(), dict(total=5, input=3, output=2, cacheRead=11,
                                            cacheWrite=None, reasoning=7, cacheIncluded=None))
        self.receipt(dict(input_tokens=0, output_tokens=0, cached_input_tokens=0,
                          reasoning_output_tokens=0), 工人="agy")
        usage = self.usage()
        for key in ("input", "output", "total", "cacheRead", "reasoning"):
            self.assertIs(type(usage[key]), int)
            self.assertEqual(usage[key], 0)
        self.assertIsNone(usage["cacheIncluded"])

    def test_agy_partial_and_invalid_counts(self):
        self.receipt(dict(cached_input_tokens=7), 工人="agy")
        self.assertEqual(self.usage(), dict(total=None, input=None, output=None, cacheRead=7,
                                            cacheWrite=None, reasoning=None, cacheIncluded=None))
        for bad in (True, -1, "4", 1.5, LIMIT + 1):
            with self.subTest(bad=bad):
                self.receipt(dict(INCLUDED, cached_input_tokens=bad, reasoning_output_tokens=bad), 工人="agy")
                self.assertEqual(self.usage(), dict(total=27, input=19, output=8, cacheRead=None,
                                                    cacheWrite=None, reasoning=None, cacheIncluded=None))
                self.receipt(dict(INCLUDED, input_tokens=bad, reasoning_output_tokens=15), 工人="agy")
                self.assertEqual(self.usage(), dict(total=None, input=None, output=8, cacheRead=11,
                                                    cacheWrite=None, reasoning=15, cacheIncluded=None))

    def test_opencode_flattened_parts_and_reported_total(self):
        for raw, expected in ((SEPARATE, 59), (dict(SEPARATE, total=83), 83)):
            self.receipt(raw, 工人="opencode", 模型="lab/sample")
            usage = self.usage()
            self.assertEqual(usage, dict(total=expected, input=13, output=6, cacheRead=30,
                                         cacheWrite=7, reasoning=3, cacheIncluded=False))
            self.assertIs(usage["cacheIncluded"], False)
        self.receipt(dict(total=0), 工人="opencode")
        self.assertEqual(self.usage(), dict(total=0, input=None, output=None, cacheRead=None,
                                            cacheWrite=None, reasoning=None, cacheIncluded=False))

    def test_missing_zero_and_partial(self):
        for raw in (None, {}, [], HIDDEN, {"备注": HIDDEN}):
            self.receipt(raw)
            self.assertIsNone(self.usage())
        self.receipt(dict(input_tokens=0, output_tokens=0, cached_input_tokens=0))
        usage = self.usage()
        for key in ("input", "output", "total", "cacheRead"):
            self.assertIs(type(usage[key]), int)
            self.assertEqual(usage[key], 0)
        self.receipt(dict(output_tokens=9))
        self.assertIsNone(self.usage()["total"])
        self.assertEqual(self.usage()["output"], 9)
        for key in SEPARATE:
            self.receipt({k: v for k, v in SEPARATE.items() if k != key}, 工人="opencode")
            self.assertIsNone(self.usage()["total"])

    def test_bad_numbers_and_overflow(self):
        for bad in (True, False, -1, 3.0, 2.5, "7", {}, [], None, float("inf"), float("nan"), LIMIT + 1):
            with self.subTest(value=bad):
                self.receipt(dict(input_tokens=bad, output_tokens=4))
                usage = self.usage()
                self.assertEqual((usage["input"], usage["output"], usage["total"]), (None, 4, None))
                self.receipt(dict(SEPARATE, cache_write_input_tokens=bad), 工人="opencode")
                self.assertIsNone(self.usage()["total"])
                self.receipt(dict(total=bad), 工人="opencode")
                self.assertIsNone(self.usage())
        self.receipt(dict(input_tokens=LIMIT, output_tokens=0))
        self.assertEqual(self.usage()["total"], LIMIT)
        self.receipt(dict(input_tokens=LIMIT, output_tokens=1))
        self.assertIsNone(self.usage()["total"])
        self.receipt(dict(SEPARATE, reasoning=LIMIT), 工人="opencode")
        self.assertIsNone(self.usage()["total"])
        path = self.receipt(dict(input_tokens=1234, output_tokens=1))
        path.write_bytes(path.read_bytes().replace(b"1234", b"9" * 6000))
        self.assertIsNone(self.usage()["input"])
        self.assertIsNone(self.usage()["total"])

    def test_subset_bounds_and_mixed_formats(self):
        self.receipt(dict(INCLUDED, cached_input_tokens=20, reasoning_output_tokens=9))
        usage = self.usage()
        self.assertEqual((usage["total"], usage["cacheRead"], usage["reasoning"]), (27, None, None))
        for worker, raw in (("codex", dict(INCLUDED, input=0)), ("agy", dict(INCLUDED, total=12)),
                            ("opencode", dict(SEPARATE, input_tokens=1, total=55)),
                            ("opencode", dict(SEPARATE, cache={"read": 2})),
                            ("agy", dict(INCLUDED, thinking_tokens=1))):
            self.receipt(raw, 工人=worker)
            self.assertIsNone(self.usage())

    def test_only_matched_receipt(self):
        info = self.receipt(None).with_name("运行信息.json")
        info.write_text(json.dumps(dict(工人="codex", 模型="sample-1", 档位="high", 用量=INCLUDED)))
        self.assertIsNone(self.usage())
        for conflict in (dict(任务号=B), dict(轮次="r2"), dict(工人="agy"), dict(工人="other"),
                         dict(模型="sample-2"), dict(思考档位="low"), dict(退出码=False),
                         dict(进程组已回收=False), dict(状态="准备失败"), dict(错误=[HIDDEN])):
            with self.subTest(conflict=conflict):
                self.receipt(INCLUDED, **conflict)
                self.assertIsNone(self.usage())
        self.receipt(INCLUDED)
        info.write_text(json.dumps(dict(任务编号=B, 工人="codex")))
        self.assertIsNone(self.usage())
        info.unlink()
        self.receipt(INCLUDED, 工人=None)
        self.assertIsNone(self.usage())

    def test_legacy_receipt_uses_only_verified_worker(self):
        folder = self.receipt(None).parent
        old = dict(退出码=0, 用量=INCLUDED)
        (folder / "回执.json").write_text(json.dumps(old), encoding="utf-8")
        self.assertIsNone(self.usage())
        info = folder / "运行信息.json"
        info.write_text(json.dumps(dict(工人="agy", 用量=SEPARATE)), encoding="utf-8")
        row = self.rows()[A, "r1"]
        self.assertEqual((row["worker"], row["model"], row["usage"]["total"]), ("agy", "", 27))
        info.write_text(json.dumps(dict(工人="opencode")), encoding="utf-8")
        self.assertIsNone(self.usage())

    def test_arrival_and_loss_of_receipt(self):
        path = self.receipt(INCLUDED)
        path.with_name("运行信息.json").write_text(json.dumps(dict(工人="codex", 用量=INCLUDED)))
        path.unlink()
        with patch.object(self.state.records.api.board, "proc_alive") as probe:
            self.assertIsNone(self.usage())
            self.receipt(INCLUDED)
            self.assertEqual(self.usage()["total"], 27)
            path.unlink()
            self.assertIsNone(self.usage())
            probe.assert_not_called()

    def test_duplicate_fields_rejected_then_recover(self):
        path = self.receipt(INCLUDED)
        self.assertEqual(self.usage()["total"], 27)
        data = path.read_bytes()
        for old, new in ((b'"input_tokens"', b'"input_tokens": 1, "input_tokens"'),
                         (b'{', '{"用量": {}, '.encode())):
            path.write_bytes(data.replace(old, new, 1))
            with self.assertRaisesRegex(ValueError, "字段重复"):
                self.state()
        self.receipt(dict(input_tokens=4, output_tokens=1))
        self.assertEqual(self.usage()["total"], 5)

    def test_selection_replacement_and_removal(self):
        self.card(B)
        self.receipt(INCLUDED)
        self.receipt(SEPARATE, A, "r2", 工人="opencode", 模型="lab/sample")
        path = self.receipt(dict(input_tokens=6, output_tokens=4), B, 工人="agy")
        self.receipt(dict(input_tokens=7, output_tokens=8), B, "trial")
        first = self.rows()
        named, = [key for task, key in first if task == B and key != "r1"]
        self.assertEqual(first[B, "r1"]["usage"]["total"], 10)
        first[A, "r1"]["usage"]["total"] = -1
        stamp = path.stat()
        swap = path.with_suffix(".new")
        swap.write_bytes(path.read_bytes().replace(b'"input_tokens": 6', b'"input_tokens": 8'))
        os.utime(swap, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        swap.replace(path)
        for selection in (A, B):
            rows = self.rows(selection)
            self.assertEqual({key: row["usage"]["total"] for key, row in rows.items()},
                             {(A, "r1"): 27, (A, "r2"): 59, (B, "r1"): 12, (B, named): 15})
        path.unlink()
        self.assertIsNone(self.rows()[B, "r1"].get("usage"))
        self.receipt(dict(input_tokens=1, output_tokens=0), B)
        self.assertEqual(self.rows(B)[B, "r1"]["usage"]["total"], 1)

    def test_warm_cache_read_budget(self):
        count = 200
        for i in range(1, count + 1):
            task = "QA-20000101-%02d" % i
            if task != A:
                self.card(task)
            self.receipt(dict(input_tokens=i, output_tokens=1), task)
        with patch.object(records, "read_fixed", wraps=records.read_fixed) as reads, \
                patch.object(self.state.records.api.activity, "describe", return_value={}) as history:
            start = time.monotonic()
            first = self.state(A)
            middle = time.monotonic()
            self.assertEqual((len(first["tasks"]), reads.call_count, history.call_count), (count, count + 1, 1))
            reads.reset_mock()
            history.reset_mock()
            warm = self.state(B)
            end = time.monotonic()
            self.assertEqual((reads.call_count, history.call_count), (0, 1))
            for task in warm["tasks"]:
                self.assertEqual(task["rounds"][0]["usage"]["total"], int(task["id"].split("-")[-1]) + 1)
            self.receipt(INCLUDED, A)
            self.assertEqual(self.rows(B)[A, "r1"]["usage"]["total"], 27)
            self.assertEqual(reads.call_count, 1)
            print("合成 %d 轮，冷读 %.1f ms，热读 %.1f ms，机器记录与索引读取 201/0/1 次" %
                  (count, 1000 * (middle - start), 1000 * (end - middle)))


if __name__ == "__main__":
    unittest.main()
