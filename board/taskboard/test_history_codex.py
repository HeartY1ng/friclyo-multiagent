"""只使用本轮 TMPDIR 内临时生成的合成会话和回执。"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import history_codex as history

MAX = 2**53 - 1
START = dict(type="event_msg", payload=dict(type="task_started"))
DATE = "2025-04-03T19:30:21"
HIDDEN = "合成内容不外显"


def meta(thread, **kw):
    return dict(type="session_meta", payload=dict(id=thread, **kw))


def usage(n):
    return dict(input_tokens=n - n // 4, cached_input_tokens=n // 3, output_tokens=n // 4,
                reasoning_output_tokens=n // 8, total_tokens=n)


def token(n, last=None, stamp=DATE):
    info = dict(total_token_usage=usage(n), last_token_usage=usage(n if last is None else last))
    return dict(type="event_msg", payload=dict(type="token_count", info=info), timestamp=stamp)


def lines(path, *items):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        for item in items:
            stream.write((item if isinstance(item, bytes) else json.dumps(item).encode()) + b"\n")
    return path


class History(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.root = self.base / "data"
        self.live = self.home / ".codex/sessions"
        self.db = self.home / ".codex/state_5.sqlite"
        self.archive = self.home / ".codex/archived_sessions"

    def session(self, name, *items, folder=None):
        return lines((folder or self.live) / (name + ".jsonl"), *items)

    def receipt(self, rnd, tid, i=9, o=3, task="TEST-x", **extra):
        path = self.root / "交付" / task / rnd
        obj = dict(任务编号=task, 轮次编号=rnd, 工人="codex", threadId=tid, 结束=DATE,
                   用量=dict(input_tokens=i, output_tokens=o, cached_input_tokens=7,
                           reasoning_output_tokens=2), 正文=HIDDEN)
        obj.update(extra)
        lines(path / "回执.json", obj)
        lines(path / "events.jsonl", dict(type="thread.started", thread_id=tid))
        return path

    def index(self, *records, wal=False):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        if wal:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.execute("CREATE TABLE threads(id, tokens_used, created_at, updated_at, source, title)")
        db.commit()
        if wal:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        db.executemany("INSERT INTO threads VALUES(?, ?, ?, ?, ?, ?)",
                       [(*record, HIDDEN) for record in records])
        db.commit()
        return db

    def control(self, rnd, tid, *events, task="legacy", **receipt):
        obj = dict(任务编号=task, 轮次编号=rnd, 工人="codex", 退出码=125, 结束=DATE)
        obj.update(receipt)
        lines(self.root / "交付" / task / rnd / "回执.json", obj)
        dest = self.root / "运行时/控制/codex" / task / rnd / "events.jsonl"
        return lines(dest, dict(type="thread.started", thread_id=tid), *events)

    def rows(self):
        rows = history.collect(self.home, self.root)
        self.assertEqual([r["source"] for r in rows], ["codex", "codex_worker", "codex_index"])
        for row in rows:
            self.assertEqual(set(row), set("source total count missing duplicates start end".split()))
            for key in ("count", "missing", "duplicates", "total"):
                if key != "total" or row[key] is not None:
                    self.assertIs(type(row[key]), int)
                    self.assertTrue(0 <= row[key] <= MAX)
        self.assertNotIn(HIDDEN, json.dumps(rows, ensure_ascii=False, allow_nan=False))
        return rows

    def test_no_data_then_real_zero(self):
        for row in self.rows():
            self.assertEqual((row["total"], row["count"], row["start"], row["end"]), (None, 0, "", ""))
        self.session("zero", meta("zero"), token(0, stamp=None))
        self.receipt("run", "also-zero", 0, 0, 结束=None)
        for row in self.rows()[:2]:
            self.assertEqual((row["total"], row["count"], row["start"], row["end"]), (0, 1, "", ""))

    def test_last_valid_local_days_and_duplicate_snapshot(self):
        early = "2025-01-01T00:20:00.123Z"
        late = "2025-03-02T15:03:00+08:00"
        self.session("2025/01/01/x", meta(HIDDEN), START, token(10, stamp=early), START,
                     token(36, 26, late), token(36, 26, DATE), dict(type="response_item",
                     payload=token(500)["payload"]), b'{"type":"event_msg","payload":{"type":"token_count"')
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"], row["duplicates"]), (36, 1, 1))
        self.assertEqual(row["start"], datetime(2025, 1, 1, 0, 20, tzinfo=timezone.utc).astimezone().date().isoformat())
        self.assertEqual(row["end"], datetime.fromisoformat(late).astimezone().date().isoformat())

    def test_actual_total_and_partial_trailing_counts(self):
        value = token(15)
        value["payload"]["info"]["total_token_usage"]["total_tokens"] = 18
        self.session("actual", meta("a"), value, dict(type="event_msg", payload=dict(type="token_count", info=None)))
        self.assertEqual(self.rows()[0]["total"], 18)

    def test_first_metadata_and_archive_longer_copy(self):
        self.session("a", meta("p"), START, token(90))
        sub = dict(subagent=dict(thread_spawn=dict(parent_thread_id="p")))
        self.session("b", meta("child", source=sub), meta("p"), token(90), START, token(94, 4))
        self.session("c", meta("child", source=sub), meta("p"), token(90), START, token(94, 4),
                     token(102, 8), folder=self.archive)
        self.session("d", meta("other", forked_from_id="p"), token(90), START, token(100, 10))
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"]), (112, 3))
        self.assertGreaterEqual(row["duplicates"], 1)

    def test_review_sibling_chain_partial_and_full_overlap(self):
        self.session("parent", meta("p"), START, token(100))
        review = dict(parent_thread_id="p", source=dict(subagent="review"))
        self.session("a", meta("a", **review), token(100), START, token(115, 15), token(130, 15))
        self.session("b", meta("b", **review), token(115, 15), START, token(130, 15), token(142, 12))
        self.session("c", meta("c", **review), token(130, 15), START, token(142, 12))
        self.session("d", meta("d", **review), token(142, 12), START, token(142, 12))
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"]), (142, 3))
        self.assertGreaterEqual(row["duplicates"], 2)

    def test_overlap_with_sparse_cumulative_samples(self):
        for name in ("a", "b"):
            self.session(name, meta(name, parent_thread_id="p"), token(100), START, token(150, 20))
        self.assertEqual(self.rows()[0]["total"], 50)
        self.session("b", meta("b", parent_thread_id="p"), token(100), START, token(130, 30), token(150, 20))
        self.assertEqual(self.rows()[0]["total"], 50)

        self.session("a", meta("a", parent_thread_id="p"), token(100), START,
                     token(150, 20), token(155, 5), token(160, 5))
        self.assertEqual(self.rows()[0]["total"], 60)

    def test_sparse_prefix_both_orders(self):
        self.session("parent", meta("p"), START, token(100))
        left, right = token(120, 20), token(130, 10)
        for a, b in ((left, right), (right, left)):
            with self.subTest(left_first=a is left):
                for name, mid in (("a", a), ("b", b)):
                    self.session(name, meta(name, parent_thread_id="p"), token(100), START,
                                 mid, token(150, 20))
                self.assertEqual(self.rows()[0], dict(source="codex", total=150, count=2,
                                                      duplicates=3, missing=0, start=DATE[:10], end=DATE[:10]))

    def test_sparse_prefix_different_bases(self):
        self.session("parent", meta("p"), START, token(100))
        for a, b in ((100, 110), (110, 100)):
            with self.subTest(first_base=a):
                for name, base, mid in (("a", a, 120), ("b", b, 130)):
                    self.session(name, meta(name, parent_thread_id="p"), token(base), START,
                                 token(mid, 10), token(150, 20))
                row = self.rows()[0]
                self.assertEqual((row["total"], row["count"]), (150, 2))

    def test_sparse_shared_tail_then_unique_steps(self):
        self.session("parent", meta("p"), START, token(100))
        for name, mid, tail in (("a", token(120, 20), token(167, 7, "2025-04-04T12:00:00")),
                                ("b", token(130, 10), token(173, 13, "2025-04-05T12:00:00"))):
            self.session(name, meta(name, parent_thread_id="p"), token(100), START,
                         mid, token(150, 20), token(160, 10), tail)
        # 共享到 160，分开后各自增加 7 和 13。
        self.assertEqual(self.rows()[0], dict(source="codex", total=180, count=3, duplicates=4,
                                              missing=0, start=DATE[:10], end="2025-04-05"))

    def test_sparse_independent_prefixes(self):
        self.session("a", meta("a", parent_thread_id="p"), token(100), START,
                     token(120, 20), token(150, 20))
        changed, partial = token(150, 20), token(150, 20)
        changed["payload"]["info"]["total_token_usage"]["cached_input_tokens"] += 1
        del partial["payload"]["info"]["last_token_usage"]["input_tokens"]
        for parent, end, expected in (("q", token(150, 20), 100), ("p", token(150, 19), 100),
                                      ("p", changed, 100), ("p", partial, 100), ("p", token(155, 25), 105)):
            with self.subTest(parent=parent, end=end):
                self.session("b", meta("b", parent_thread_id=parent), token(100), START,
                             token(130, 10), end)
                row = self.rows()[0]
                self.assertEqual((row["total"], row["count"], row["duplicates"]), (expected, 2, 2))

    def test_truncated_copy_cannot_hide_baseline(self):
        child = meta("x", parent_thread_id="p")
        self.session("x", child, START, token(120, 20))
        self.session("copy", child, token(100), START, token(120, 20), folder=self.archive)
        self.assertEqual(self.rows()[0]["total"], 20)

    def test_long_copy_recovers_baseline_in_both_orders(self):
        self.session("parent", meta("p"), START, token(100))
        child = meta("c", parent_thread_id="p")
        short = (child, token(100), START, token(120, 20))
        long = (child, START, token(120, 20), token(150, 30))
        for live, archive in ((long, short), (short, long)):
            with self.subTest(long_first=live is long):
                self.session("c", *live)
                self.session("c", *archive, folder=self.archive)
                self.assertEqual(self.rows()[0], dict(source="codex", total=150, count=2, missing=0,
                                                      duplicates=2, start=DATE[:10], end=DATE[:10]))

    def test_baseline_needs_consistent_overlap(self):
        child = meta("c", parent_thread_id="p")
        self.session("c", child, START, token(120, 20), token(150, 30))
        changed, partial = token(120, 20), token(120, 20)
        changed["payload"]["info"]["total_token_usage"]["cached_input_tokens"] += 1
        del partial["payload"]["info"]["last_token_usage"]["input_tokens"]
        for event in (token(121, 21), token(120, 19), changed, partial):
            self.session("copy", child, token(100), START, event)
            self.assertEqual(self.rows()[0]["total"], 150)
        self.session("copy", meta("c", parent_thread_id="q"), token(100), START, token(120, 20))
        self.assertEqual(self.rows()[0]["total"], 150)
        for base in (90, 100):
            self.session(str(base), child, token(base), START, token(120, 20))
        self.assertEqual(self.rows()[0]["total"], 150)

    def test_later_overlap_sibling_and_reset(self):
        child = meta("c", parent_thread_id="p")
        self.session("short", child, token(100), START, token(120, 10))
        self.session("sibling", meta("s", parent_thread_id="p"), token(120, 10), START,
                     token(150, 30), token(160, 10))
        self.session("long", child, START, token(110, 10), token(120, 10), token(150, 30))
        self.assertEqual(self.rows()[0]["total"], 60)
        # 同样的交点出现在明确重置之后，不能从新计量段再扣 100。
        self.session("long", child, token(200), START, token(110), token(120, 10), token(150, 30))
        self.assertEqual(self.rows()[0]["total"], 160)

    def test_equal_independent_and_distinct_fingerprints(self):
        for name in ("first", "second"):
            self.session(name, meta(name), token(20))
        self.session("other", meta("other", parent_thread_id="q"), START, token(20))
        for name, part in (("a", None), ("b", "total_token_usage"), ("c", "last_token_usage")):
            item = token(20)
            if part:
                item["payload"]["info"][part]["cached_input_tokens"] += 1
            self.session(name, meta(name, parent_thread_id="p"), START, item)
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"], row["duplicates"]), (120, 6, 0))

    def test_reset_after_inheritance_and_repeat(self):
        self.session("x", meta("x", parent_thread_id="gone"), token(80), START, token(80),
                     token(9), token(9), START, token(19, 10))
        self.session("y", meta("y", source={"subagent": "review"}), token(30), START, token(37, 7))
        self.assertEqual(self.rows()[0]["total"], 26)

    def test_last_after_reset_and_uncertain_regression(self):
        self.session("fresh", meta("new"), START, token(90), START, token(6), token(8, 2))
        self.session("bad", meta("bad"), START, token(15), token(10, 3))
        row = self.rows()[0]
        self.assertEqual((row["total"], row["missing"]), (23, 1))

    def test_bad_numbers_and_invalid_json(self):
        for i, bad in enumerate([True, "5", None, -3, 1.0, MAX + 1, {}, float("nan")]):
            event = token(5)
            event["payload"]["info"]["total_token_usage"]["total_tokens"] = bad
            self.session(str(i), meta(str(i)), event)
            self.receipt(str(i), str(i), bad, 2)
        self.session("bad", b'{"type":"session_meta","payload":{"id":"x","id":"dup"}}', token(100))
        self.receipt("missing", "x", 用量=dict(input_tokens=1))
        for row in self.rows()[:2]:
            self.assertEqual((row["total"], row["count"], row["missing"]), (None, 0, 9))

    def test_unreadable_baseline_is_not_zero(self):
        pre = token(100)
        pre["payload"]["info"]["total_token_usage"]["total_tokens"] = False
        self.session("x", meta("x", parent_thread_id="p"), pre, START, token(140, 15))
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"], row["missing"]), (None, 0, 1))
        self.session("x", meta("x", parent_thread_id="p"), pre, token(125), START, token(140, 15))
        self.assertEqual(self.rows()[0]["total"], 15)

    def test_worker_difference_and_identity(self):
        self.session("native", meta("exec", source="exec"), token(12))
        self.receipt("r1", "exec", 1, 2)
        self.receipt("night", "worker")
        self.receipt("renamed", "worker", task="unregistered")
        self.receipt("other", "no", 工人="opencode")
        self.receipt("wrong", "w1", 任务编号="wrong")
        self.receipt("wrong2", "w2", 轮次编号="wrong")
        self.receipt("alias", "w3", 任务号="other")
        bad = self.receipt("conflict", "w4")
        lines(bad / "events.jsonl", dict(type="thread.started", thread_id="other"))
        self.receipt("missing", "w5", 用量=None)
        n, w, _ = self.rows()
        self.assertEqual(n["total"], 12)
        self.assertEqual((w["total"], w["count"], w["duplicates"], w["missing"]), (12, 1, 2, 5))

    def test_worker_identity_fallback_and_conflicting_usage(self):
        self.receipt("receipt", "one", 5, 3).joinpath("events.jsonl").unlink()
        self.receipt("event", None, 1, 7).joinpath("events.jsonl").write_text(
            '{"type":"thread.started","thread_id":"two"}\n', encoding="utf-8")
        self.receipt("missing", None)
        self.receipt("another", "three", 9, 1)
        self.receipt("copy", "three", 8, 1)
        self.assertEqual(self.rows()[1], dict(source="codex_worker", total=16, count=2, duplicates=1,
                                             missing=2, start=DATE[:10], end=DATE[:10]))

    def test_overflow_is_not_zero(self):
        for name, amount in (("a", MAX), ("b", 1)):
            self.session(name, meta(name), token(amount))
            self.receipt(name, name + "w", amount, 0)
        for row in self.rows()[:2]:
            self.assertEqual((row["total"], row["count"], row["missing"]), (None, 0, 2))

    def test_ignore_links_and_special_files(self):
        outsider = self.base / "elsewhere"
        file = self.session("wrong", meta("wrong"), token(40), folder=outsider)
        self.session("real", meta("real"), token(2))
        (self.live / "dir").symlink_to(outsider, target_is_directory=True)
        (self.live / "link.jsonl").symlink_to(file)
        self.archive.symlink_to(outsider, target_is_directory=True)
        os.link(file, self.live / "hard.jsonl")
        os.mkfifo(self.live / "pipe.jsonl")
        run = self.receipt("valid", "worker")
        for name, target in (("one", "回执.json"), ("two", "events.jsonl")):
            record = self.receipt(name, name) / target
            dest = outsider / target
            record.rename(dest)
            record.symlink_to(dest)
        (run.parent / "dir").symlink_to(run, target_is_directory=True)
        n, w, _ = self.rows()
        self.assertEqual((n["total"], n["count"], w["total"], w["count"]), (2, 1, 12, 1))

    def test_symlink_roots_and_fixed_parents(self):
        self.session("real", meta("real"), token(4))
        self.receipt("valid", "worker")
        aliases = self.base / "h", self.base / "r"
        for alias, original in zip(aliases, (self.home, self.root)):
            alias.symlink_to(original, target_is_directory=True)
        self.assertEqual([r["total"] for r in history.collect(*aliases)], [None, None, None])
        for path in (self.home / ".codex", self.root / "交付"):
            path.rename(path.with_name("tree"))
            path.symlink_to("tree", target_is_directory=True)
        self.assertEqual([r["total"] for r in self.rows()], [None, None, None])

    def test_large_ignored_line_and_bounded_event_read(self):
        self.session("a", meta("a"), token(3), b"x" * (history._LINE + 2), token(12, 9))
        path = self.receipt("named", "w")
        lines(path / "events.jsonl", dict(type="thread.started", thread_id="w"), b"{" * 2048)
        self.assertEqual([r["total"] for r in self.rows()], [12, 12, None])


    def test_inherited_only_vs_missing(self):
        self.session("copy", meta("a", parent_thread_id="absent"), token(17), START, token(17))
        self.session("only", meta("b", forked_from_id="absent"), token(17))
        self.session("empty", meta("c"), START)
        n = self.rows()[0]
        self.assertEqual((n["total"], n["count"], n["duplicates"], n["missing"]), (None, 0, 3, 1))

    def test_index_wal_read_only_and_release(self):
        a, b = 1704067200, 1704326400
        db = self.index((HIDDEN, 19, a, b, HIDDEN), ("zero", 0, a, b, "cli"),
                        ("review", 18, a, b, "xGuaRdian"), ("g", 0, a, b, "guardian"), wal=True)
        files = [self.db, Path(str(self.db) + "-wal"), Path(str(self.db) + "-shm")]
        before = [p.stat().st_size for p in files]
        self.assertTrue(all(before))
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            row = self.rows()[2]
        self.assertIn("mode=ro", connect.call_args.args[0])
        self.assertNotIn("immutable", connect.call_args.args[0])
        self.assertTrue(connect.call_args.kwargs["uri"])
        self.assertEqual(row, dict(source="codex_index", total=19, count=2, duplicates=0, missing=2,
                                   start=datetime.fromtimestamp(a).date().isoformat(),
                                   end=datetime.fromtimestamp(b).date().isoformat()))
        self.assertEqual(before, [p.stat().st_size for p in files])
        self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        self.assertEqual(self.rows()[2], row)

    def test_index_sql_projection_and_uri_escape(self):
        self.home = self.base / "home?#space name"
        self.db = self.home / ".codex/state_5.sqlite"
        self.index((HIDDEN, 5, 12, 3, HIDDEN))
        original, reads = sqlite3.connect, set()

        def check(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ and table != "sqlite_master":
                reads.add((table, column))
            return sqlite3.SQLITE_OK

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            db.set_authorizer(check)
            return db

        with patch.object(sqlite3, "connect", side_effect=connect):
            row = self.rows()[2]
        self.assertEqual((row["total"], row["start"], row["end"]), (5, "", ""))
        expected = ("id", "tokens_used", "created_at", "updated_at", "source")
        self.assertEqual(reads, {("threads", name) for name in expected})

    def test_index_union_and_duplicate_ids(self):
        self.session("x", meta("orphan"), meta("later"))
        self.session("damaged", meta("damaged", parent_thread_id=1), token(500))
        self.session("n", meta("native"), token(13))
        self.receipt("other", "worker")
        self.receipt("empty", "known", 用量=None)
        self.index(*[(key, 800, 0, 0, "guardian") for key in ("orphan", "native", "worker", "known", "damaged")],
                   ("later", 4, None, None, "cli"), ("later", 4, None, None, "cli"))
        n, w, i = self.rows()
        self.assertEqual((n["total"], w["total"], w["missing"]), (13, 12, 1))
        self.assertEqual(i, dict(source="codex_index", total=4, count=1, duplicates=6, missing=0,
                                 start="", end=""))

    def test_control_priority_duplicates_and_date(self):
        event = dict(type="turn.completed", usage=usage(20))
        self.session("s", meta("native"), token(9))
        self.session("e", meta("empty"))
        self.receipt("worker", "paid", 结束="2025-03-01T12:00:00")
        self.index(("indexed", 23, None, None, "cli"), ("guard", 9, None, None, "guardian"))
        for i, tid in enumerate(("new", "new", "paid", "native", "empty", "indexed", "guard")):
            self.control(str(i), tid, dict(type="turn.started"), dict(type="item.completed"), event,
                         threadId=None, 用量=None)
        n, w, idx = self.rows()
        self.assertEqual(n["total"], 9)
        self.assertEqual(w, dict(source="codex_worker", total=32, count=2, duplicates=6,
                                 missing=0, start="2025-03-01", end=DATE[:10]))
        self.assertEqual((idx["total"], idx["count"], idx["missing"]), (23, 1, 1))


    def test_index_bad_totals_conflicts_and_zero(self):
        self.index(*[(str(i), bad, 0, 1, "local") for i, bad in
                     enumerate((None, -1, MAX + 1, "3", 1.5, b"7"))],
                   ("", 123, 0, 1, "local"), ("unclear", 1, 0, 1, None),
                   ("both", 14, 0, 1, "local"), ("both", 16, 0, 1, "local"),
                   ("zero", 0, None, None, "local"))
        self.assertEqual(self.rows()[2], dict(source="codex_index", total=0, count=1, missing=9,
                                             duplicates=1, start="", end=""))

    def test_index_invalid_date_pairs_keep_usage(self):
        t = 1708000000
        db = self.index(("old", 17, t, None, "cli"))
        for start, end in ((t, None), (None, t), (None, None), ("bad", t), (t, 2.5),
                           (t + 1, t), (t, 2**63 - 1), (-(2**63), t), (t, 253370764800)):
            with self.subTest(start=start, end=end):
                db.execute("UPDATE threads SET created_at=?, updated_at=?", (start, end))
                db.commit()
                self.assertEqual(self.rows()[2], dict(source="codex_index", total=17, count=1,
                                                      duplicates=0, missing=0, start="", end=""))

    def test_only_complete_dates_set_range(self):
        a, b = 1704067200, 1704326400
        self.index(("early", 1, a - 86400, None, "cli"), ("late", 2, None, b + 86400, "cli"),
                   ("good", 3, a, b, "cli"))
        self.session("main", meta("main"), token(3, stamp="bad"))
        self.session("sub", meta("sub", parent_thread_id="main"), START, token(5, stamp=None))
        self.receipt("worker", "w", 结束="9999-01-01T12:00:00")
        self.control("recovered", "r", dict(type="turn.completed", usage=usage(4)), 结束=None)
        n, w, i = self.rows()
        self.assertEqual([r["total"] for r in (n, w, i)], [8, 16, 6])
        for row in (n, w):
            self.assertEqual((row["start"], row["end"]), ("", ""))
        self.assertEqual((i["start"], i["end"]), (datetime.fromtimestamp(a).date().isoformat(),
                                                  datetime.fromtimestamp(b).date().isoformat()))

    def test_index_overflow(self):
        self.index(("a", MAX, 1, 2, "local"), ("b", 1, 2, 3, "local"))
        self.assertEqual(self.rows()[2], dict(source="codex_index", total=None, count=0, missing=2,
                                             duplicates=0, start="", end=""))

    def test_index_table_and_columns_required(self):
        db = self.index(("one", 11, 1, 2, "local"))
        db.execute("ALTER TABLE threads RENAME TO other")
        for statement in ("CREATE VIEW threads AS SELECT * FROM other",
                          "CREATE TABLE threads(id, tokens_used, created_at, updated_at)",
                          "CREATE TABLE threads(id, tokens_used, source, created_at, updated_at "
                          "GENERATED ALWAYS AS (created_at+1))"):
            if "GENERATED" in statement and sqlite3.sqlite_version_info < (3, 31):
                continue
            db.execute(statement)
            db.commit()
            row = self.rows()[2]
            self.assertEqual((row["total"], row["missing"]), (None, 1))
            db.execute("DROP " + ("VIEW" if "VIEW" in statement else "TABLE") + " threads")
        db.close()
        self.db.write_bytes(b"unreadable")
        self.assertEqual(self.rows()[2]["missing"], 1)

    def test_index_locked_no_side_effect_on_measured_rows(self):
        self.session("alive", meta("live"), token(4))
        db = self.index(("indexed", 11, 1, 2, "local"))
        db.execute("BEGIN EXCLUSIVE")
        n, _, i = self.rows()
        self.assertEqual((n["total"], i["total"], i["missing"]), (4, None, 1))
        db.rollback()
        self.assertEqual(self.rows()[2]["total"], 11)

    def test_index_links_refused_before_connect(self):
        self.index(("one", 5, 0, 1, "exec")).close()
        target = self.base / "elsewhere"
        self.db.rename(target)
        with patch.object(sqlite3, "connect") as connect:
            self.db.symlink_to(target)
            self.assertIsNone(self.rows()[2]["total"])
            self.db.unlink()
            os.link(target, self.db)
            self.assertIsNone(self.rows()[2]["total"])
            self.db.unlink()
            target.rename(self.db)
            for suffix in ("-wal", "-shm", "-journal"):
                side = Path(str(self.db) + suffix)
                side.symlink_to(target)
                self.assertIsNone(self.rows()[2]["total"])
                side.unlink()
            connect.assert_not_called()

    def test_index_closed_wal_no_sidecar_creation(self):
        db = self.index(("one", 5, 0, 1, "exec"), wal=True)
        self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        db.close()
        # 部分平台关闭后保留旁文件，显式构造仅有合成主库的情形。
        for suffix in ("-wal", "-shm"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)
        self.assertIsNone(self.rows()[2]["total"])
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_control_requires_matching_receipt(self):
        done = dict(type="turn.completed", usage=usage(20))
        for i, extra in enumerate((dict(工人="other"), dict(任务编号="bad"), dict(轮次编号="bad"),
                                   dict(退出码="125"), dict(退出码=0), dict(退出码=125.0),
                                   dict(用量=usage(5)), dict(threadId="known"), dict(用量={}))):
            self.control(str(i), str(i), done, **extra)
        self.control("gone", "gone", done)
        (self.root / "交付/legacy/gone/回执.json").unlink()
        with patch.object(history, "_control") as control:
            w = self.rows()[1]
            control.assert_not_called()
        self.assertEqual((w["count"], w["missing"]), (0, 8))

    def test_control_unfinished_ambiguous_or_corrupt(self):
        done = dict(type="turn.completed", usage=usage(12))
        failed = dict(type="turn.failed")
        cases = [(), (dict(type="turn.started"),), (failed,), (done, failed), (done, done),
                 (done, dict(type="thread.started", thread_id="other")),
                 (dict(done, thread_id="other"),), (dict(done, usage=None),),
                 (dict(done, usage=dict(input_tokens=1)),), (done, dict(type="turn.started")),
                 (done, b"{"), (done, b"x" * (history._LINE + 1))]
        for bad in (MAX, True, "1", 1.0, -1):
            cases.append((dict(done, usage=dict(input_tokens=bad, output_tokens=1)),))
        for i, events in enumerate(cases):
            self.control(str(i), str(i), *events)
        self.control("removed", "a", done).unlink()
        lines(self.control("none", "b", done), done)
        self.control("conflict", "c", done)
        lines(self.root / "交付/legacy/conflict/events.jsonl", dict(type="thread.started", thread_id="d"))
        w = self.rows()[1]
        self.assertEqual((w["total"], w["count"], w["missing"]), (None, 0, len(cases) + 3))

    def test_control_zero_local_start_and_conflicting_copies(self):
        done = dict(type="turn.completed", usage=usage(0))
        self.control("zero", "zero", done, 结束=None)
        lines(self.root / "交付/legacy/zero/events.jsonl", dict(type="thread.started", thread_id="zero"))
        self.control("one", "conflict", done)
        self.control("two", "conflict", dict(done, usage=usage(19)))
        self.assertEqual(self.rows()[1], dict(source="codex_worker", total=0, count=1, missing=1,
                                             duplicates=1, start="", end=""))

    def test_control_identical_thread_marker_and_empty_local(self):
        self.control("same", HIDDEN, dict(type="thread.started", thread_id=HIDDEN),
                     dict(type="turn.completed", usage=dict(input_tokens=5, output_tokens=2)))
        lines(self.root / "交付/legacy/same/events.jsonl")
        w = self.rows()[1]
        self.assertEqual((w["total"], w["count"], w["missing"]), (7, 1, 0))

    def test_control_links(self):
        done = dict(type="turn.completed", usage=usage(8))
        for rnd in ("file", "dir", "hard", "receipt", "local"):
            src = self.control(rnd, rnd, done)
            if rnd == "dir":
                src = src.parent
            elif rnd == "receipt":
                src = self.root / "交付/legacy/receipt/回执.json"
            elif rnd == "local":
                (self.root / "交付/legacy/local/events.jsonl").symlink_to(src)
                continue
            dest = self.base / rnd
            if rnd == "hard":
                os.link(src, dest)
            else:
                src.rename(dest)
                src.symlink_to(dest, target_is_directory=rnd == "dir")
        w = self.rows()[1]
        self.assertEqual((w["total"], w["count"], w["missing"]), (None, 0, 5))


if __name__ == "__main__":
    unittest.main()
