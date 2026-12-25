"""离线核对 Codex 原生会话、工人回执和旧索引。仅 collect 返回匿名统计。"""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime

_MAX = 2**53 - 1
_LINE = 1024 * 1024
_LIMIT = 250_000
_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
           "reasoning_output_tokens", "total_tokens")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _row(source):
    return dict(source=source, total=None, count=0, missing=0, duplicates=0, start="", end="")


def _add(row, amount, start, end):
    row["total"] = (row["total"] or 0) + amount
    row["count"] += 1
    # 用量独立有效。仅合并完整的当地日期区间，防止不同记录的单端日期拼接。
    if not (start and end and start <= end <= datetime.now().date().isoformat()):
        return
    row["start"] = min(row["start"] or start, start)
    row["end"] = max(row["end"], end)


def _day(value):
    if not isinstance(value, str) or len(value) > 50:
        return ""
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value).astimezone().date().isoformat()
    except (ValueError, OSError, OverflowError):
        return ""


def _number(value):
    if type(value) is not int or not 0 <= value <= _MAX:
        raise ValueError
    return value


def _identifier(value):
    if not isinstance(value, str) or not 0 < len(value) <= 256 or value.strip() != value:
        raise ValueError
    return value


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _json(raw):
    if len(raw) > _LINE:
        raise ValueError
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                     parse_int=lambda s: int(s) if len(s) <= 17 else None)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


@contextmanager
def _directory(base, parts):
    fd = os.open(base, _DIR)
    try:
        for part in parts:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _regular(directory, name):
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError
    return before


@contextmanager
def _file(directory, name):
    # 逐级用目录描述符打开，拒绝软链接、硬链接、管道和扫描中被替换的文件。
    before = _regular(directory, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(fd)
        if not os.path.samestat(before, current) or current.st_nlink != 1:
            raise ValueError
        yield stream


def _files(base, parts, row, workers=False):
    """只遍历指定树。回执固定两层目录，不进入工人产物。"""
    remaining = _LIMIT

    def visit(fd, names):
        nonlocal remaining
        if workers and len(names) == 2:
            yield fd, names, "回执.json"
            return
        with os.scandir(fd) as entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0:
                    row["missing"] += 1
                    return
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if len(names) >= 24:
                            row["missing"] += 1
                            continue
                        child = os.open(entry.name, _DIR, dir_fd=fd)
                        try:
                            yield from visit(child, names + (entry.name,))
                        finally:
                            os.close(child)
                    elif not workers and entry.name.endswith(".jsonl"):
                        yield fd, names, entry.name
                except OSError:
                    row["missing"] += 1

    try:
        with _directory(base, parts) as fd:
            yield from visit(fd, ())
    except FileNotFoundError:
        pass
    except OSError:
        row["missing"] += 1


def _usage(obj):
    if not isinstance(obj, dict):
        raise ValueError
    # 总数以实际计量为准；缺少明细时仍可读累计，但不能据此认定跨线程重合。
    return tuple(_number(obj[key]) if key in obj else None for key in _FIELDS[:-1]) + (
        _number(obj.get("total_tokens")),)


def _family(meta):
    source = meta.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
    for obj in (meta, spawn, sub):
        if isinstance(obj, dict):
            parent = obj.get("parent_thread_id") or obj.get("forked_from_id")
            if parent:
                return _identifier(parent), True
    return None, sub is not None or source == "subagent"


class _Session:
    def __init__(self, thread, meta):
        self.thread = thread
        self.parent, self.derived = _family(meta)
        self.started = False
        self.base = self.latest = None
        self.start = self.end = ""
        self.steps = []
        self.repeats = 0
        self.bad = self.unknown_base = False

    def invalid(self):
        self.bad = True
        if self.derived and not self.started:
            self.unknown_base = True

    def record(self, info, timestamp):
        total = _usage(info.get("total_token_usage"))
        last = info.get("last_token_usage")
        last = _usage(last) if last is not None else None
        value = total[-1]
        if self.derived and not self.started:
            # 审查可继承兄弟线程的累计，父文件本身不一定留有这条记录。
            self.base = value
            self.unknown_base = False
            return
        if self.unknown_base:
            # 基线损坏时不能按零扣除；仅明确从零计量才可恢复。
            if value and (not last or value != last[-1]):
                return
            self.base = None
            self.unknown_base = False
        previous = self.latest if self.latest is not None else self.base
        if previous == value and (value or self.latest is not None):
            self.repeats += 1
            return
        if previous is not None and value < previous:
            # 重置须有从零开始的证据；无法解释的回退不覆盖最后有效值。
            if value and (not last or last[-1] != value):
                self.bad = True
                return
            self.base = previous = None
            self.steps.clear()
            self.start = self.end = ""
        day = _day(timestamp)
        if self.parent:
            key = (self.parent, total, last) if last and None not in total + last else None
            self.steps.append((key, previous or 0, day))
        elif day:
            self.start = min(self.start or day, day)
            self.end = max(self.end, day)
        self.latest = value

    def quality(self):
        # 相同累计优先保留有继承边界和较完整明细的副本。
        value = -1 if self.latest is None else self.latest
        return value, self.base is not None, len(self.steps), not self.bad, bool(self.start)

    def restore_base(self, copies):
        if self.base is not None or not self.steps:
            return
        first, _, day = self.steps[0]
        if not first:
            return
        # 同一线程还须有父级、累计和末次明细均相同的交点。基线冲突时不扣。
        keys = {key for key, _, _ in self.steps if key}
        bases = {copy.base for copy in copies if any(k in keys for k, _, _ in copy.steps)}
        if len(bases) != 1:
            return
        base = bases.pop()
        _, total, last = first
        # 首段必须容得下末次用量，明确从零重置的副本不能再继承。
        if 0 < base <= total[-1] - last[-1]:
            self.base = base
            self.steps[0] = first, base, day

    def include(self, row, seen):
        if not self.parent:
            _add(row, self.latest - (self.base or 0), self.start, self.end)
            return
        # 同胞按基线升序计入。完整交点覆盖从已计基线到该点的整个前缀，
        # 即使两份记录保留的中间采样不同，也只累加交点之后的独有增量。
        upper = self.latest
        amount = 0
        start = end = ""
        kept = False
        for key, lower, day in reversed(self.steps):
            if key and key in seen:
                row["duplicates"] += 1
                upper = min(upper, seen[key])
                continue
            if key:
                seen[key] = self.base or 0
            if lower >= upper and self.latest:
                continue
            amount += upper - lower
            upper = lower
            kept = True
            if day:
                start = min(start or day, day)
                end = max(end, day)
        if kept:
            _add(row, amount, start, end)


def _lines(stream):
    # 仅读到打开时已有的文件末尾，超长行分块跳过。
    left = os.fstat(stream.fileno()).st_size
    while left:
        raw = stream.readline(min(left, _LINE + 1))
        if not raw:
            break
        left -= len(raw)
        if len(raw) <= _LINE:
            yield raw
            continue
        yield None
        while left and raw and not raw.endswith(b"\n"):
            raw = stream.readline(min(left, _LINE))
            left -= len(raw)


def _session(stream, budget, present):
    session = None
    for raw in _lines(stream):
        if raw is None:
            if session is None:
                return None  # 不可把后续父元数据误认作本文件身份。
            session.invalid()
            continue
        # 大部分行是正文、工具或上下文，先做廉价筛选，不保留原行。
        if b'"token_count"' not in raw and b'"task_started"' not in raw and b'"session_meta"' not in raw:
            continue
        try:
            event = _json(raw)
            payload = event.get("payload")
            if session is None and event.get("type") == "session_meta":
                if not isinstance(payload, dict):
                    return None
                # 即使后续亲缘字段或计量受损，首元数据中的有效身份仍排除索引。
                thread = _identifier(payload.get("id"))
                present.add(thread)
                session = _Session(thread, payload)
            if not session or event.get("type") != "event_msg" or not isinstance(payload, dict):
                continue
            if payload.get("type") == "task_started":
                session.started = True
            if payload.get("type") == "token_count" and payload.get("info") is not None:
                info = payload["info"]
                if not isinstance(info, dict):
                    raise ValueError
                if session.parent and budget[0] <= 0:
                    session.invalid()
                    return session
                before = len(session.steps)
                session.record(info, event.get("timestamp"))
                budget[0] -= len(session.steps) - before
        except (ValueError, RecursionError):
            if not session:
                return None
            session.invalid()
    return session


def _native(home, row):
    present = set()
    sessions = {}
    copies = {}
    budget = [_LIMIT]
    for name in ("sessions", "archived_sessions"):
        for fd, _, file in _files(home, (".codex", name), row):
            try:
                with _file(fd, file) as stream:
                    item = _session(stream, budget, present)
            except (OSError, ValueError):
                item = None
            if not item:
                row["missing"] += 1
                continue
            old = sessions.get(item.thread)
            if old:
                row["duplicates"] += 1
                if old.quality() >= item.quality():
                    item, old = old, item
                if old.base is not None and old.steps:
                    copies.setdefault(old.thread, []).append(old)
            sessions[item.thread] = item

    # 副本全部选定后、同胞排序前恢复基线，避免依赖遍历顺序。
    for thread, others in copies.items():
        sessions[thread].restore_base(others)
    seen = {}
    # 先登记覆盖范围更广、明细更完整的同胞，再扣后续副本的重合段。
    for item in sorted(sessions.values(), key=lambda s: (s.base or 0, -len(s.steps), s.thread)):
        row["duplicates"] += item.repeats + int(item.base is not None)
        if item.latest is None:
            # 只有可信继承基线时已记过重复，不再把没有增量当成缺项。
            row["missing"] += int(item.base is None or item.bad)
        else:
            row["missing"] += int(item.bad)
            item.include(row, seen)
    return present, {key for key, item in sessions.items() if item.latest is not None}


def _thread(fd, receipt):
    thread = receipt.get("threadId")
    if thread is not None:
        thread = _identifier(thread)
    try:
        with _file(fd, "events.jsonl") as events:
            raw = events.readline(_LINE + 1)
            if not raw and thread is None:
                return None
            first = _json(raw)
            if first.get("type") != "thread.started":
                raise ValueError
            other = _identifier(first.get("thread_id"))
            if thread is not None and thread != other:
                raise ValueError
            return other
    except FileNotFoundError:
        return thread


def _pair(usage):
    if not isinstance(usage, dict):
        raise ValueError
    pair = tuple(_number(usage.get(k)) for k in ("input_tokens", "output_tokens"))
    _number(sum(pair))
    return pair


def _control(root, task, rnd, local):
    # 只从已核对的目录名定位控制文件。读到末尾才可排除第二个线程或完成事件。
    thread = pair = None
    started = False
    with _directory(root, ("运行时", "控制", "codex", task, rnd)) as fd:
        with _file(fd, "events.jsonl") as stream:
            before = os.fstat(stream.fileno())
            for raw in _lines(stream):
                if raw is None:
                    raise ValueError
                event = _json(raw)
                kind = event.get("type")
                if kind == "thread.started":
                    other = _identifier(event.get("thread_id"))
                    if started or pair is not None or thread not in (None, other):
                        raise ValueError
                    thread = other
                    if local is not None and local != thread:
                        raise ValueError
                elif kind == "turn.started":
                    if not thread or started or pair is not None:
                        raise ValueError
                    started = True
                elif kind == "turn.completed":
                    if not thread or pair is not None:
                        raise ValueError
                    pair = _pair(event.get("usage"))
                elif kind in ("turn.failed", "error"):
                    raise ValueError
                if "thread_id" in event and event["thread_id"] != thread:
                    raise ValueError
            after = os.fstat(stream.fileno())
            if before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
                raise ValueError
    if pair is None:
        raise ValueError
    return thread, pair


def _remember(row, records, thread, pair, day):
    if thread in records:
        row["duplicates"] += 1
        old, date = records[thread]
        # 同一身份的回执互相矛盾时不凭目录顺序选取用量。
        if old != pair:
            pair = None
        day = min(day or date, date or day)
    records[thread] = pair, day


def _include_workers(row, records, excluded=()):
    for thread, (pair, day) in records.items():
        if thread in excluded:
            row["duplicates"] += 1
        elif pair is None:
            row["missing"] += 1
        else:
            _add(row, sum(pair), day, day)


def _workers(root, row, metered):
    known, records, recovered = set(), {}, {}
    for fd, (task, rnd), name in _files(root, ("交付",), row, workers=True):
        try:
            try:
                with _file(fd, name) as stream:
                    obj = _json(stream.read(_LINE + 1))
            except FileNotFoundError:
                continue
            if obj.get("工人") != "codex":
                continue
            if (obj.get("任务编号") != task or obj.get("轮次编号") != rnd or
                    any(obj.get(k, v) != v for k, v in (("任务号", task), ("任务", task), ("轮次", rnd)))):
                raise ValueError
            thread = _thread(fd, obj)
            usage, code = obj.get("用量"), obj.get("退出码")
            day = _day(obj.get("结束"))
            if (type(code) is int and code == 125 and usage is None and obj.get("threadId") is None):
                thread, pair = _control(root, task, rnd, thread)
                _remember(row, recovered, thread, pair, day)
                continue
            if thread is None:
                raise ValueError
            known.add(thread)
            if thread in metered:
                row["duplicates"] += 1
                continue
            _remember(row, records, thread, _pair(usage), day)
        except (OSError, ValueError, RecursionError):
            row["missing"] += 1
    _include_workers(row, records)
    return known, recovered


_DB = "state_5.sqlite"


def _check_index(fd):
    # SQLite 即使只读也可能创建缺少的 WAL 辅助文件，先核对文件头和同名旁文件。
    with _file(fd, _DB) as stream:
        header = stream.read(20)
        main = os.fstat(stream.fileno())
    if header[:16] != b"SQLite format 3\0" or header[18:] not in (b"\1\1", b"\2\2"):
        raise ValueError
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            side = _regular(fd, _DB + suffix)
        except FileNotFoundError:
            side = None
        if header[18] == 2 and suffix != "-journal" and (
                side is None or (suffix == "-shm" and not side.st_size)):
            raise ValueError
    return main


def _read_index(home, fd, row):
    main = _check_index(fd)
    path = home / ".codex" / _DB
    uri = path.absolute().as_uri() + "?mode=ro&readonly_shm=1"
    # 不返回 source 原文。限制字段大小和行数，日期转换、跨来源排重均在释放读锁后做。
    query = """
        SELECT CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB))<=1024 THEN id END,
               CASE WHEN typeof(tokens_used)='integer' THEN tokens_used END,
               CASE WHEN typeof(created_at)='integer' THEN created_at END,
               CASE WHEN typeof(updated_at)='integer' THEN updated_at END,
               CASE WHEN typeof(source)='text' THEN source LIKE '%guardian%' END
        FROM main.threads LIMIT ?
    """
    records = {}
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        if not os.path.samestat(main, _regular(fd, _DB)) or not os.path.samestat(
                os.fstat(fd), os.stat(path.parent, follow_symlinks=False)):
            raise ValueError
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        # 只接受实体表及普通列，避免通过视图或计算列间接取得其他内容。
        if sqlite3.sqlite_version_info >= (3, 37):
            shape = db.execute("PRAGMA main.table_list('threads')").fetchone()
            if not shape or shape[2] != "table":
                raise ValueError
        elif not db.execute("SELECT 1 FROM main.sqlite_master WHERE name='threads' "
                            "AND type='table' AND rootpage>0").fetchone():
            raise ValueError
        columns = {col[1] for col in db.execute("PRAGMA main.table_info(threads)")}
        if not {"id", "tokens_used", "created_at", "updated_at", "source"} <= columns:
            raise ValueError
        for i, (key, total, start, end, guardian) in enumerate(db.execute(query, (_LIMIT + 1,))):
            if i == _LIMIT:
                raise ValueError
            try:
                thread = _identifier(key)
            except ValueError:
                row["missing"] += 1
                continue
            value = total, start, end, guardian
            if thread in records:
                row["duplicates"] += 1
                if records[thread] != value:
                    value = None
            records[thread] = value
    return records


def _local_day(seconds):
    if seconds is not None:
        try:
            return datetime.fromtimestamp(seconds).date().isoformat()
        except (ValueError, OSError, OverflowError):
            pass
    return ""


def _index(home, row, excluded):
    try:
        with _directory(home, (".codex",)) as fd:
            records = _read_index(home, fd, row)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, sqlite3.Error):
        row["missing"] += 1
        return set()
    for thread, value in records.items():
        if thread in excluded:
            row["duplicates"] += 1
        elif value is None or value[3] != 0:
            # 原文遗失的 guardian 无法剥离继承，即使累计为零也待核。
            row["missing"] += 1
        else:
            total, start, end, _ = value
            try:
                amount = _number(total)
            except ValueError:
                row["missing"] += 1
                continue
            if start is not None and end is not None and start > end:
                start = end = None
            _add(row, amount, _local_day(start), _local_day(end))
    return set(records)


def collect(home, root):
    """只在显式调用时扫描，返回固定顺序的三行。"""
    native, worker, index = _row("codex"), _row("codex_worker"), _row("codex_index")
    present, metered = _native(home, native)
    known, recovered = _workers(root, worker, metered)
    # 有文件但没有用量也不能拿索引猜补。收尾失败的控制事件仅补三者均未覆盖的线程。
    excluded = present | known
    excluded.update(_index(home, index, excluded))
    _include_workers(worker, recovered, excluded)
    rows = [native, worker, index]
    for row in rows:
        if (row["total"] or 0) > _MAX:
            row.update(total=None, missing=row["missing"] + row["count"], count=0, start="", end="")
    return rows
