"""历史用量离线测试。仅在入口 TMPDIR 内生成合成数据。"""
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import history_other as history


STAMP = "2024-02-01T00:01:00Z"
MS = 1706745660000
DAY = datetime.fromtimestamp(MS / 1000, timezone.utc).astimezone().date().isoformat()
PRIVATE = "合成正文不入统计"
LIMIT = 2**53 - 1


def write(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    return path


def database(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as db:
        db.execute("CREATE TABLE message(id TEXT, session_id TEXT, time_created, time_updated, data TEXT)")
        db.executemany("INSERT INTO message VALUES(?,?,?,?,?)", rows)
        db.commit()
    return path


def message(mid, sid, tokens, role="assistant", updated=MS):
    data = dict(role=role, tokens=tokens, content=PRIVATE)
    return mid, sid, MS, updated, json.dumps(data)


def event(sid, mid):
    return dict(sessionID=sid, part=dict(sessionID=sid, messageID=mid, text=PRIVATE))


def assistant(req, mid, out=2, **fields):
    usage = dict(input_tokens=1, output_tokens=out, cache_read_input_tokens=3,
                 cache_creation_input_tokens=4, cache_creation=dict(ephemeral_5m_input_tokens=4))
    return dict(type="assistant", requestId=req, timestamp=STAMP,
                message=dict(id=mid, content=PRIVATE, usage=usage, **fields))


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve())
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home, self.root = self.base / "home", self.base / "root"
        self.main = self.home / ".local/share/opencode/opencode.db"
        self.runtime = self.root / "运行时/opencode"
        self.projects = self.home / ".claude/projects"

    def rows(self):
        rows = history.collect(self.home, self.root)
        self.assertEqual([r["source"] for r in rows], ["opencode", "opencode_worker", "claude_code", "agy"])
        self.assertNotIn(PRIVATE, json.dumps(rows, ensure_ascii=False, allow_nan=False))
        for r in rows:
            self.assertEqual(set(r), set("source total count missing duplicates start end".split()))
            for key in ("count", "missing", "duplicates", "total"):
                if key == "total" and not r["count"]:
                    self.assertIsNone(r[key])
                else:
                    self.assertIs(type(r[key]), int)
                    self.assertTrue(0 <= r[key] <= LIMIT)
        return rows

    def receipt(self, name, usage, worker="opencode", events=(), **extra):
        path = self.root / "交付" / "unregistered" / name / "回执.json"
        data = dict(任务编号="unregistered", 轮次编号=name, 工人=worker, 用量=usage,
                    状态="失败", 退出码=1, 开始=STAMP, 结束=STAMP, 错误=[PRIVATE])
        data.update(extra)
        write(path, data)
        if events:
            write(path.with_name("events.jsonl"), *events)
        return path

    def test_empty(self):
        for row in self.rows():
            self.assertEqual(row, dict(source=row["source"], total=None, count=0, missing=0,
                                       duplicates=0, start="", end=""))

    def test_databases_and_worker_difference(self):
        shared = message("a", "s", dict(total=17, input=12))
        parts = dict(input=1, output=2, reasoning=3, cache=dict(read=4, write=5))
        database(self.main, shared, message("b", "s", parts), message("u", "s", dict(total=99), "user"))
        database(self.runtime / "a/b/opencode.db", shared, message("c", "t", dict(total=2)))
        self.receipt("by-session", dict(total=32), events=[event("s", "x")])
        self.receipt("by-message", dict(total=2), events=[event("different", "c")])
        self.receipt("named", dict(total=9), events=[dict(part=dict(sessionID="z", messageID="y"))])
        self.receipt("r1", dict(total=9), events=[event("z", "y")])
        local, worker, _, _ = self.rows()
        self.assertEqual(local, dict(source="opencode", total=34, count=3, duplicates=1,
                                     missing=0, start=DAY, end=DAY))
        self.assertEqual(worker, dict(source="opencode_worker", total=9, count=1, duplicates=3,
                                      missing=0, start=DAY, end=DAY))

    def test_worker_identity_and_missing(self):
        flat = dict(input=1, output=2, reasoning=3, cached_input_tokens=4, cache_write_input_tokens=5)
        self.receipt("flat", flat, events=[dict(sessionID="flat")])
        self.receipt("preferred", dict(flat, total=20), events=[event("override", "m")])
        self.receipt("short", dict(input=7, output=8), events=[event("bad", "a")])
        self.receipt("absent", dict(total=18))
        self.receipt("mixed", dict(total=30), events=[dict(sessionID="a", part=dict(sessionID="b"))])
        self.receipt("wrong", dict(total=999), events=[event("x", "x")], 任务编号="other")
        self.receipt("failure", None)
        w = self.rows()[1]
        self.assertEqual((w["total"], w["count"], w["missing"]), (35, 2, 5))

    def test_agy_failed_and_replayed(self):
        usage = dict(input_tokens=8, output_tokens=3, cached_input_tokens=17, reasoning_output_tokens=22)
        self.receipt("r1", usage, "agy", threadId="same")
        self.receipt("again", usage, "agy", threadId="same")
        self.receipt("no-id", usage, "agy")
        self.receipt("wrong", usage, "agy", threadId="other", 轮次编号="r1")
        self.receipt("failed", None, "agy", threadId="absent")
        self.assertEqual(self.rows()[3], dict(source="agy", total=11, count=1, missing=3,
                                             duplicates=1, start=DAY, end=DAY))

    def test_claude_aliases_and_stream(self):
        write(self.projects / "a.jsonl", assistant("r", "m"), assistant(None, "m2", 4),
              assistant("f", "f", 100, model="<synthetic>"), assistant("g", "g", 100, isSynthetic=True),
              dict(type="user", content=PRIVATE))
        write(self.projects / "sub/agents/b.jsonl", assistant("r", "m2", 8), assistant("r", "m3", 5),
              assistant(None, "native"), assistant(None, None))
        self.assertEqual(self.rows()[2], dict(source="claude_code", total=26, count=2,
                                             duplicates=3, missing=1, start=DAY, end=DAY))

    def test_zero_invalid_and_corruption(self):
        bad = (True, -1, "1", 1.5, LIMIT + 1, None)
        database(self.main, message("zero", "s", dict(total=0)),
                 *(message(str(i), "s", dict(total=v)) for i, v in enumerate(bad)),
                 ("?", "s", MS, MS, "{"), message("parts", "s", dict(input=3, output=4)))
        write(self.projects / "bad.jsonl", *[assistant(str(i), str(i), v) for i, v in enumerate(bad)])
        self.receipt("r1", dict(input_tokens=LIMIT, output_tokens=1), "agy", threadId="overflow")
        local, _, claude, agy = self.rows()
        self.assertEqual((local["total"], local["count"], local["missing"]), (0, 1, 8))
        self.assertEqual((claude["total"], claude["missing"]), (None, 6))
        self.assertEqual((agy["total"], agy["missing"]), (None, 1))

    def test_conflicting_snapshots(self):
        database(self.main, message("same", "s", dict(total=25)))
        database(self.runtime / "latest/opencode.db", message("same", "s", dict(total=21), updated=MS + 1))
        self.receipt("one", dict(total=7), events=[event("round", "x")])
        self.receipt("two", dict(total=9), events=[event("round", "y")])
        self.receipt("a", dict(input_tokens=1, output_tokens=2), "agy", threadId="tid")
        self.receipt("b", dict(input_tokens=4, output_tokens=3), "agy", threadId="tid")
        local, worker, _, agy = self.rows()
        for row, amount in ((local, 21), (worker, 9), (agy, 7)):
            self.assertEqual((row["total"], row["count"], row["duplicates"], row["missing"]),
                             (amount, 1, 1, 1))

    def test_wal_no_side_effects(self):
        path = database(self.main, message("x", "s", dict(total=7)))
        with closing(sqlite3.connect(str(path))) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))

        def snapshot():
            return (path.parent.stat().st_mtime_ns,
                    {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in path.parent.iterdir()})

        before = snapshot()
        self.assertEqual(set(before[1]), {"opencode.db"})
        self.assertEqual(self.rows()[0]["total"], 7)
        self.assertEqual(snapshot(), before)
        with closing(sqlite3.connect(str(path))) as writer:
            writer.execute("INSERT INTO message VALUES(?,?,?,?,?)", message("y", "s", dict(total=9)))
            writer.commit()
            before = snapshot()
            self.assertIn("opencode.db-wal", before[1])
            self.assertIn("opencode.db-shm", before[1])
            # 如宿主一样独立于写进程采集，避免同进程复用写连接的可写 SHM 映射。
            code = ("import json,runpy,sys; from pathlib import Path; "
                    "collect=runpy.run_path(sys.argv[1])['collect']; "
                    "print(json.dumps(collect(Path(sys.argv[2]),Path(sys.argv[3]))[0]))")
            out = subprocess.check_output([sys.executable, "-I", "-B", "-c", code,
                                           history.__file__, self.home, self.root], timeout=10)
            row = json.loads(out)
            self.assertEqual((row["total"], row["count"], row["missing"]), (16, 2, 0))
            self.assertEqual(snapshot(), before)

    def test_wal_sources_and_read_mode(self):
        shared = message("a", "s", dict(total=7))
        zero = dict(input=0, output=0, reasoning=0, cache=dict(read=0, write=0))
        other = self.runtime / "a ?#/nested/opencode.db"
        self.receipt("included", dict(total=7), events=[event("s", "x")])
        self.receipt("by-id", dict(total=3), events=[event("different", "b")])
        self.receipt("extra", dict(total=11), events=[event("extra", "e")])
        original, queries = sqlite3.connect, []

        def connect(filename, **kw):
            db = original(filename, **kw)
            if filename != ":memory:":
                self.assertTrue(kw["uri"])
                self.assertIn("mode=ro", filename)
                self.assertNotIn("immutable", filename)
                queries.append([])
                db.set_trace_callback(queries[-1].append)
            return db

        with ExitStack() as stack:
            for path, extra in ((self.main, message("zero", "s", zero)),
                                (other, message("b", "t", dict(total=3)))):
                writer = stack.enter_context(closing(sqlite3.connect(str(database(path)))))
                writer.execute("PRAGMA journal_mode=WAL")
                writer.executemany("INSERT INTO message VALUES(?,?,?,?,?)", [shared, extra])
                writer.commit()
            with patch.object(history.sqlite3, "connect", connect):
                local, worker = self.rows()[:2]
        self.assertEqual(len(queries), 2)
        for sql in queries:
            self.assertEqual(sql[0], "PRAGMA query_only=ON")
            self.assertLess(sql.index("BEGIN"), next(i for i, s in enumerate(sql) if "SELECT" in s))
        for row, expected in ((local, (10, 3, 1, 0)), (worker, (11, 1, 2, 0))):
            self.assertEqual((row["total"], row["count"], row["duplicates"], row["missing"]), expected)

    def test_unsafe_sidecars_never_opened(self):
        path = database(self.main, message("a", "s", dict(total=7)))
        sentinel = self.base / "sentinel"
        sentinel.write_bytes(b"synthetic")

        def rejected():
            before = {p.name: p.lstat() for p in path.parent.iterdir()}
            with patch.object(history.sqlite3, "connect", wraps=sqlite3.connect) as connect:
                row = self.rows()[0]
            connect.assert_called_once_with(":memory:")
            self.assertEqual((row["total"], row["missing"]), (None, 1))
            self.assertEqual(before, {p.name: p.lstat() for p in path.parent.iterdir()})
            self.assertEqual(sentinel.read_bytes(), b"synthetic")

        for ext in ("-shm", "-wal", "-journal"):
            side = path.with_name(path.name + ext)
            side.symlink_to(sentinel)
            rejected()
            side.unlink()
            os.link(sentinel, side)
            rejected()
            side.unlink()
            if ext != "-shm":  # 非空回滚日志或缺 SHM 的 WAL
                side.write_bytes(b"pending")
                rejected()
                side.unlink()

    def test_wal_changes_discard_whole_batch(self):
        path = database(self.main, message("a", "s", dict(total=7)))
        database(self.runtime / "good/opencode.db", message("ok", "other", dict(total=5)))
        self.receipt("valid", dict(total=7), events=[event("s", "a")])
        with closing(sqlite3.connect(str(path))) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO message VALUES(?,?,?,?,?)", message("b", "s", dict(total=2)))
            writer.commit()
            day = history._day

            def during_read(value):
                if not during_read.changed:
                    writer.execute("INSERT INTO message VALUES(?,?,?,?,?)", message("c", "s", dict(total=3)))
                    writer.commit()
                    during_read.changed = True
                return day(value)

            during_read.changed = False
            with patch.object(history, "_day", during_read):
                local, worker = self.rows()[:2]
            self.assertTrue(during_read.changed)
            self.assertEqual((local["total"], local["count"], local["missing"]), (5, 1, 1))
            self.assertEqual((worker["total"], worker["duplicates"]), (7, 0))
            self.assertEqual(self.rows()[0]["total"], 17)

    def test_reject_links(self):
        other = self.base / "synthetic"
        db = database(other / "opencode.db", message("x", "s", dict(total=100)))
        self.main.parent.mkdir(parents=True)
        self.main.symlink_to(db)
        self.runtime.mkdir(parents=True)
        (self.runtime / "via-dir").symlink_to(other, target_is_directory=True)
        self.projects.mkdir(parents=True)
        fake = write(other / "log.jsonl", assistant("x", "m"))
        (self.projects / "link.jsonl").symlink_to(fake)
        os.link(fake, self.projects / "hard.jsonl")
        path = self.receipt("r1", dict(total=100))
        path.with_name("events.jsonl").symlink_to(write(other / "e", event("s", "x")))
        receipt = self.receipt("r2", dict(input_tokens=1, output_tokens=2), "agy", threadId="t")
        os.link(receipt, other / "copy")
        self.assertEqual([r["total"] for r in self.rows()], [None] * 4)

    def test_bounded_lines_and_projection(self):
        path = write(self.projects / "stream.jsonl", assistant("real", "mid"))
        valid = path.read_bytes()
        path.write_bytes(b"{" + b"x" * 1100 + b"\n{\n" + valid)
        write(self.projects / "outside.txt", assistant("fake", "f"))
        write(self.home / ".claude/other.jsonl", assistant("wrong", "w"))
        with patch.object(history, "_LINE", 512), patch.object(history.json, "loads",
                                                               side_effect=AssertionError("整行解码")):
            row = self.rows()[2]
        self.assertEqual((row["total"], row["count"], row["missing"]), (10, 1, 2))

    def test_many_paths_and_message_only(self):
        shared = message("common", "s", dict(total=2))
        database(self.main, shared)
        for i in range(61):
            folder = self.runtime / ("库 ?#%d" % i) / "nested"
            database(folder / "opencode.db", shared, message(str(i), "s", dict(total=1)))
        database(self.runtime / "other.db", message("ignored", "other", dict(total=88)))
        database(self.main.parent / "nested/opencode.db", message("unused", "unused", dict(total=99)))
        with closing(sqlite3.connect(str(self.main))) as db:
            for name in ("part", "session"):
                db.execute("CREATE TABLE " + name + "(tokens)")
                db.execute("INSERT INTO " + name + " VALUES(1234)")
            db.commit()
        row = self.rows()[0]
        self.assertEqual((row["total"], row["count"], row["duplicates"]), (63, 62, 61))

    def test_missing_dates_and_overflow(self):
        self.receipt("zero", dict(total=0), events=[event("z", "m")], 开始="bad", 结束=None)
        self.receipt("limit", dict(input_tokens=LIMIT, output_tokens=0), "agy", threadId="one")
        self.receipt("more", dict(input_tokens=1, output_tokens=0), "agy", threadId="two")
        _, worker, _, agy = self.rows()
        self.assertEqual((worker["total"], worker["start"], worker["end"]), (0, "", ""))
        self.assertEqual((agy["count"], agy["missing"]), (1, 1))

    def test_partial_overlap_requires_evidence(self):
        database(self.main, message("known", "s", dict(total=7)))
        self.receipt("more", dict(total=10), events=[event("s", "known"), event("s", "unknown")])
        self.receipt("known", dict(total=7), events=[dict(part=dict(messageID="known"))])
        self.receipt("unknown", dict(total=90), events=[dict(part=dict(messageID="unconfirmed"))])
        local, worker = self.rows()[:2]
        self.assertEqual(local["total"], 7)
        self.assertIsNone(worker["total"])
        self.assertEqual(worker["duplicates"], 2)
        self.assertEqual(worker["missing"], 2)

    def test_db_projection_and_invalid_table(self):
        database(self.main, message("a", "s", dict(total=13)))
        with closing(sqlite3.connect(str(self.main))) as db:
            db.execute("ALTER TABLE message ADD COLUMN body")
            db.execute("CREATE TABLE part(tokens)")
        self.runtime.mkdir(parents=True)
        with closing(sqlite3.connect(str(self.runtime / "opencode.db"))) as db:
            db.execute("CREATE VIEW message AS SELECT 1")
        original, columns = sqlite3.connect, set()

        def audit(op, table, column, *args):
            if op == sqlite3.SQLITE_READ and table != "sqlite_master":
                columns.add((table, column))
            return sqlite3.SQLITE_OK

        def connect(filename, **kw):
            if filename != ":memory:":
                self.assertIs(kw.get("uri"), True)
                self.assertIn("mode=ro", filename)
                self.assertIn("immutable=1", filename)
            conn = original(filename, **kw)
            conn.set_authorizer(audit)
            return conn

        with patch.object(history.sqlite3, "connect", connect):
            row = self.rows()[0]
        self.assertEqual((row["total"], row["missing"]), (13, 1))
        self.assertEqual(columns, {("message", c) for c in ("id", "session_id", "time_created",
                                                            "time_updated", "data")})

    def test_dates_and_untrusted_receipts(self):
        self.receipt("first", dict(total=8), events=[event("f", "m")], 开始="2024-01-02T00:01:00Z")
        self.receipt("wrong-alias", dict(total=98), events=[event("x", "other")], 任务号="elsewhere")
        self.receipt("codex", dict(input_tokens=10, output_tokens=4), "codex", threadId="ignore")
        self.receipt("no-id", dict(total=9), events=[event("", "empty")])
        self.receipt("zero", dict(input_tokens=0, output_tokens=0), "agy", threadId="zero")
        _, worker, _, agy = self.rows()
        expected = datetime.fromisoformat("2024-01-02T00:01:00+00:00").astimezone().date().isoformat()
        self.assertEqual((worker["start"], worker["end"], worker["total"], worker["missing"]),
                         (expected, DAY, 8, 2))
        self.assertEqual((agy["total"], agy["count"], agy["missing"]), (0, 1, 0))


if __name__ == "__main__":
    unittest.main()
