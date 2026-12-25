"""离线历史计量。只接受调用方给定的两个根目录，不保留原始记录。"""
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import os
import sqlite3
import stat


_LIMIT = 2**53 - 1
_LINE = 8 << 20
_KEYS = 1_000_000
_ERRORS = (OSError, ValueError, OverflowError, RecursionError, sqlite3.Error)


def _number(n):
    return type(n) is int and 0 <= n <= _LIMIT


def _sum(*parts):
    if all(map(_number, parts)) and sum(parts) <= _LIMIT:
        return sum(parts)


def _day(value):
    try:
        if _number(value):  # OpenCode 的 time_created / time_updated 为毫秒
            return datetime.fromtimestamp(value / 1000).date().isoformat()
        if isinstance(value, str) and len(value) <= 64:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().date().isoformat()
    except (ValueError, OSError, OverflowError):
        pass
    return ""


def _key(kind, value):
    if isinstance(value, str) and 0 < len(value) <= 512 and value.strip() == value and value.isprintable():
        return hashlib.blake2b(value.encode(), digest_size=16, person=kind).digest()


class _Usage:
    """同一记录可有多个标识，后到的记录也能连接先前分开的两组。"""

    def __init__(self, source):
        self.source = source
        self.parent = {}
        self.best = {}
        self.conflicts = set()
        self.missing = self.duplicates = 0

    def _find(self, key):
        while key != self.parent[key]:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def add(self, keys, amount, start, end="", *, covered=False, partial=False, updated=0, session=None):
        keys = set(keys) - {None}
        if not keys or amount is None or sum(k not in self.parent for k in keys) > _KEYS - len(self.parent):
            self.missing += 1
            return
        groups = {self._find(k) for k in keys if k in self.parent}
        root = next(iter(groups or keys))
        self.duplicates += len(groups)
        # 库以更新时间优先；流式和工人累计快照只选一条完整的较大读数。
        if start and end and start > end:
            start = end = ""
        item = (covered, updated, amount, start or end, end or start, session)
        for group in groups:
            self.parent[group] = root
            old = self.best.pop(group)
            if group in self.conflicts or (self.source != "claude_code" and old[2] != amount):
                self.conflicts.discard(group)
                self.conflicts.add(root)
            item = max(item, old)
        for k in keys:
            self.parent[k] = root
        if partial:
            self.conflicts.add(root)
        self.best[root] = item

    def row(self):
        total = count = 0
        start = end = ""
        missing, duplicates = self.missing + len(self.conflicts), self.duplicates
        for covered, _, n, first, last, _ in self.best.values():
            if covered:
                duplicates += 1
            elif total + n > _LIMIT:
                missing += 1
            else:
                total += n
                count += 1
                if first and (not start or first < start):
                    start = first
                end = max(end, last)
        return dict(source=self.source, total=total if count else None, count=count,
                    missing=min(missing, _LIMIT), duplicates=min(duplicates, _LIMIT),
                    start=start, end=end)


def _files(base, fixed, suffix, depth, exact=False):
    """从给定根逐级打开，固定路径直接定位，回执只走任务/轮次两层。"""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(path, parent, left, prefix):
        try:
            fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
        except OSError:
            return
        try:
            if prefix:
                yield from walk(path / prefix[0], fd, left, prefix[1:])
            elif not left and suffix != ".jsonl":
                if stat.S_ISREG(os.stat(suffix, dir_fd=fd, follow_symlinks=False).st_mode):
                    yield fd, path / suffix
            else:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if left and entry.is_dir(follow_symlinks=False):
                            yield from walk(path / entry.name, fd, left - 1, ())
                        elif not exact and (entry.name == suffix or
                                            (suffix == ".jsonl" and entry.name.endswith(suffix))):
                            if entry.is_file(follow_symlinks=False):
                                yield fd, path / entry.name
        except OSError:
            return
        finally:
            os.close(fd)

    if ".." not in base.parts:
        yield from walk(base, None, depth, fixed)


@contextmanager
def _open(folder, name):
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as stream:
        check = os.fstat(fd)
        if not os.path.samestat(info, check) or check.st_nlink != 1:
            raise ValueError
        yield stream


def _lines(folder, name):
    with _open(folder, name) as stream:
        while True:
            line = stream.readline(_LINE + 1)
            if not line:
                return
            if len(line) > _LINE:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(_LINE)
                yield None
            elif line.strip():
                yield line


# SQL 只将类型正确的标量交回 Python。json_extract 单独使用会把布尔值变成 0/1。
def _fields(names, kind="text"):
    return ", ".join(
        f"CASE WHEN json_type(data,'$.{name}')='{kind}' THEN json_extract(data,'$.{name}') END"
        for name in names.split())


_TOKENS = "tokens.total tokens.input tokens.output tokens.reasoning tokens.cache.read tokens.cache.write"
_DB = f"""
    SELECT CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB))<=512 THEN id END,
        CASE WHEN typeof(session_id)='text' AND length(CAST(session_id AS BLOB))<=512 THEN session_id END,
        CASE WHEN typeof(time_created)='integer' THEN time_created END,
        CASE WHEN typeof(time_updated)='integer' THEN time_updated END,
        CASE WHEN length(CAST(data AS BLOB))>{_LINE} THEN NULL WHEN json_valid(data) THEN json_array(
            {_fields(_TOKENS, "integer")}
        ) END
    FROM message
    WHERE CASE WHEN length(CAST(data AS BLOB))>{_LINE} THEN 1
               WHEN json_valid(data) THEN json_extract(data,'$.role')='assistant' ELSE 1 END
"""


def _stable(path, stream):
    # SQLite 按路径打开。核对主库身份，连同旁文件的出现、消失和替换一起检查。
    state = {}
    wal_size = 0
    for ext in ("", "-wal", "-shm", "-journal"):
        try:
            info = path.with_name(path.name + ext).lstat()
        except FileNotFoundError:
            if not ext:
                raise
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        if not ext and not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        if ext == "-journal" and info.st_size:
            raise ValueError
        if ext == "-wal":
            wal_size = info.st_size
        state[ext] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if wal_size and "-shm" not in state:
        raise ValueError
    return state


def _database(folder, path, local, seen):
    pending = []
    missing = 0
    with _open(folder, path.name) as stream:
        before = _stable(path, stream)
        # 已有 WAL 和 SHM 时让 SQLite 读取已提交帧，并请求 Unix VFS 只读打开 SHM。
        # 无日志时用 immutable 避免新建旁文件。
        option = "readonly_shm=1" if "-wal" in before and "-shm" in before else "immutable=1"
        uri = path.absolute().as_uri() + "?mode=ro&" + option
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")  # 表结构及计量共用一个读快照。
            if before != _stable(path, stream):
                raise ValueError
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message' "
                              "AND type='table' AND rootpage>0").fetchone():
                raise ValueError
            for mid, sid, created, updated, raw in db.execute(_DB):
                msg, session = _key(b"m", mid), _key(b"s", sid)
                total, *parts = json.loads(raw) if raw else (None, None)
                n = total if _number(total) else _sum(*parts)
                if not msg or not session or n is None:
                    missing += 1
                    continue
                if len(pending) >= _KEYS:
                    raise ValueError
                pending.append((msg, session, n, _day(created) or _day(updated),
                                updated if _number(updated) else 0))
        if before != _stable(path, stream):
            raise ValueError
    local.missing += missing
    for msg, session, n, day, updated in pending:
        if len(seen) >= _KEYS and session not in seen:
            local.missing += 1
            continue
        seen.setdefault(session, 0)
        local.add([msg], n, day, updated=updated, session=session)


# JSONL 按行绑定到内存查询；正文、工具参数和嵌套缓存明细均不进入投影。
_INPUT = " FROM (SELECT CAST(? AS TEXT) AS data)"
_EVENT = "SELECT " + _fields("sessionID part.sessionID messageID part.messageID") + _INPUT
_COUNTS = ("message.usage.input_tokens message.usage.output_tokens "
           "message.usage.cache_read_input_tokens message.usage.cache_creation_input_tokens")
_CLAUDE = f"""
    SELECT {_fields("requestId message.id timestamp")},
           {_fields(_COUNTS, "integer")}
    {_INPUT}
    WHERE json_extract(data,'$.type')='assistant'
      AND lower(coalesce(json_extract(data,'$.message.model'),'')) NOT IN ('<synthetic>', 'synthetic')
      AND NOT coalesce(json_extract(data,'$.isApiErrorMessage'), 0)
      AND NOT coalesce(json_extract(data,'$.isSynthetic'), 0)
      AND NOT coalesce(json_extract(data,'$.message.isSynthetic'), 0)
"""


def _claude(db, home, usage):
    for folder, path in _files(home, (".claude", "projects"), ".jsonl", 64):
        try:
            for line in _lines(folder, path.name):
                if line is None:
                    usage.missing += 1
                    continue
                try:
                    item = db.execute(_CLAUDE, (line,)).fetchone()
                    if item:
                        req, mid, stamp, *parts = item
                        usage.add([_key(b"r", req), _key(b"m", mid)], _sum(*parts), _day(stamp))
                except _ERRORS:
                    usage.missing += 1
        except _ERRORS:
            usage.missing += 1


def _events(db, folder):
    sessions, messages = set(), set()
    for line in _lines(folder, "events.jsonl"):
        if line is None:
            raise ValueError
        sid, sub, mid, part = db.execute(_EVENT, (line,)).fetchone()
        for value in (sid, sub):
            if value is not None:
                sessions.add(_key(b"s", value))
        for value in (mid, part):
            if value is not None:
                messages.add(_key(b"m", value))
        if len(sessions) > 1 or len(messages) > 16384 or (mid and part and mid != part):
            raise ValueError
    if None in sessions or None in messages:
        raise ValueError
    return next(iter(sessions), None), messages


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _workers(db, root, seen, worker, agy):
    for folder, path in _files(root, ("交付",), "回执.json", 2, exact=True):
        target = None
        try:
            with _open(folder, path.name) as stream:
                raw = stream.read(_LINE + 1)
            if len(raw) > _LINE:
                continue
            receipt = json.loads(raw, object_pairs_hook=_unique,
                                 parse_int=lambda x: int(x) if len(x) <= 16 else None)
            if not isinstance(receipt, dict) or receipt.get("工人") not in ("opencode", "agy"):
                continue
            target = agy if receipt["工人"] == "agy" else worker
            task, name = path.parent.parent.name, path.parent.name
            usage = receipt.get("用量")
            if (receipt.get("任务编号") != task or receipt.get("轮次编号") != name
                    or any(receipt.get(k, task) != task for k in ("任务", "任务号"))
                    or receipt.get("轮次", name) != name or not isinstance(usage, dict)):
                raise ValueError
            start, end = _day(receipt.get("开始")), _day(receipt.get("结束"))
            if target is agy:
                n = _sum(usage.get("input_tokens"), usage.get("output_tokens"))
                target.add([_key(b"t", receipt.get("threadId"))], n, start, end)
            else:
                n = usage.get("total")
                if not _number(n):
                    n = _sum(*(usage.get(k) for k in ("input", "output", "reasoning",
                                                      "cached_input_tokens", "cache_write_input_tokens")))
                if n is None:
                    raise ValueError
                session, messages = _events(db, folder)
                overlap = {m for m in messages if m in seen}
                if not session and not overlap:
                    raise ValueError
                # 命中会话或消息就整轮排除。只覆盖一部分时不猜差额。
                covered = session in seen or bool(overlap)
                subtotal = seen[session] if session in seen else sum(seen[m] for m in overlap)
                target.add(messages | {session}, n, start, end,
                           covered=covered, partial=covered and n > subtotal)
        except _ERRORS:
            if target:
                target.missing += 1


def collect(home, root):
    """返回四个固定来源的可核小计；没有计量证据时保留 None。"""
    local, worker, claude, agy = map(_Usage, ("opencode", "opencode_worker", "claude_code", "agy"))
    seen = {}
    for base, prefix, depth in ((home, (".local", "share", "opencode"), 0),
                                (root, ("运行时", "opencode"), 64)):
        for folder, path in _files(base, prefix, "opencode.db", depth):
            try:
                _database(folder, path, local, seen)
            except _ERRORS:
                local.missing += 1
    # 去重后才算会话小计，释放数据库索引再读工人及 Claude 流。
    for msg, (_, _, n, _, _, session) in local.best.items():
        seen[msg] = n
        seen[session] += n
    local_row = local.row()
    del local
    with closing(sqlite3.connect(":memory:")) as db:
        _workers(db, root, seen, worker, agy)
        del seen
        _claude(db, home, claude)
    return [local_row, worker.row(), claude.row(), agy.row()]
