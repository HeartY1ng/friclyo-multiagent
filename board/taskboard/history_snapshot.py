"""手动汇总已保留的本机计量。预览不导入此命令，也不触发采集。"""
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import sys

from candidate import child_directory, directory, file_key, read_fixed, signature
from preview import (CODEX, OTHER, SUPPLEMENTS, HISTORY_FILE, HISTORY_LIMIT,
                     decode_history, history_json, history_total)

EXTRA = "历史用量补充.json"


@contextmanager
def _runtime(home, write):
    # 按目录描述符逐段打开，默认模式连目录也不创建。
    with ExitStack() as stack:
        fd = stack.enter_context(directory(home))
        for name in ("AgentWork", "运行时"):
            try:
                fd = stack.enter_context(child_directory(fd, name))
            except FileNotFoundError:
                if not write:
                    yield None
                    return
                os.mkdir(name, 0o700, dir_fd=fd)
                fd = stack.enter_context(child_directory(fd, name))
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError
        yield fd


def _supplement(fd, key):
    if key is None:
        return []
    info = os.stat(EXTRA, dir_fd=fd, follow_symlinks=False)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError
    data = history_json(read_fixed(fd, EXTRA, key, HISTORY_LIMIT))
    if (type(data) is not dict or data.keys() != {"version", "sources"}
            or type(data["version"]) is not int or data["version"] != 1):
        raise ValueError
    rows = data["sources"]
    if (type(rows) is not list or not 1 <= len(rows) <= len(SUPPLEMENTS)
            or any(type(row) is not dict or row.get("source") not in SUPPLEMENTS for row in rows)):
        raise ValueError
    return rows


def _collect(module, names, home, root):
    rows = module.collect(home, root)
    if (type(rows) is not list or len(rows) != len(names)
            or any(type(row) is not dict or row.get("source") != name
                   for row, name in zip(rows, names))):
        raise ValueError
    return rows


def _guard_empty(fd, old, rows):
    # 采集器可能以整组未知表示失败。另一组或人工补充有数也不能掩盖整组丢失。
    known = {row["source"] for row in rows if row["count"]}
    empty = [group for group in (CODEX, OTHER) if known.isdisjoint(group)]
    if old is None or not empty:
        return
    raw = read_fixed(fd, HISTORY_FILE, old, HISTORY_LIMIT)
    try:
        previous = decode_history(raw)
    except (ValueError, RecursionError):
        return  # 损坏的旧文件不能用来判断覆盖范围，仍允许重建。
    before = {row["source"] for row in previous["sources"] if row["count"]}
    if (before and not known) or any(not before.isdisjoint(group) for group in empty):
        raise ValueError


def _publish(fd, payload, old, extra):
    # 独占创建同目录私有文件，完整落盘并复核文件身份后才替换旧快照。
    name = ".历史用量-" + secrets.token_hex(12) + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    handle = os.open(name, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            os.fchmod(handle, 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(handle)
            key = signature(os.fstat(handle), HISTORY_LIMIT)
        if (key[2] != len(payload) or file_key(fd, name, HISTORY_LIMIT) != key
                or file_key(fd, EXTRA, HISTORY_LIMIT, optional=True) != extra
                or file_key(fd, HISTORY_FILE, HISTORY_LIMIT, optional=True) != old):
            raise ValueError
        os.replace(name, HISTORY_FILE, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        os.unlink(name, dir_fd=fd)
        raise


def _scan(write):
    home = Path.home()
    root = home / "AgentWork"
    configured = os.getenv("FRCLYO_HOME", "~/AgentWork")
    if (not home.is_absolute() or ".." in home.parts
            or Path(configured) not in (Path("~/AgentWork"), root)):
        raise ValueError
    with _runtime(home, write) as fd:
        old = file_key(fd, HISTORY_FILE, HISTORY_LIMIT, optional=True) if write else None
        key = file_key(fd, EXTRA, HISTORY_LIMIT, optional=True) if fd is not None else None
        extra = _supplement(fd, key)
        import history_codex
        import history_other

        stamp = datetime.now().isoformat(" ", timespec="minutes")
        rows = (_collect(history_codex, CODEX, home, root)
                + _collect(history_other, OTHER, home, root) + extra)
        result = dict(version=1, asOf=stamp, total=history_total(rows, stamp), sources=rows)
        payload = (json.dumps(result, allow_nan=False, separators=(",", ":")) + "\n").encode()
        if write:
            _guard_empty(fd, old, rows)
            with directory(root / "运行时") as current:
                if not os.path.samestat(os.fstat(current), os.fstat(fd)):
                    raise ValueError
                _publish(fd, payload, old, key)
        return payload.decode()


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args not in ([], ["--write"]):
        print("用法 python3 -B board/taskboard/history_snapshot.py [--write]", file=sys.stderr)
        return 2
    try:
        # 只输出校验后的聚合；采集器的诊断和异常文本不外传。
        with redirect_stdout(None), redirect_stderr(None):
            output = _scan(bool(args))
        sys.stdout.write(output)
    except (Exception, SystemExit):
        print("历史用量汇总失败，请检查默认根、采集模块是否整组缺数及补充文件。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
