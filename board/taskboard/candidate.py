"""本地只读入口。framework 仅保留调用签名，不从参数目录加载代码。

根目录规则源自 bin/frclyo/config.py，进程归属判断源自 board/board.py。
不加载框架配置、任务正文或完整看板。
"""
import contextlib
import os
from pathlib import Path
import re
import stat
import subprocess
import time

import _task_ledger
import _task_logic as logic
from _task_activity import Activity


if os.name == "nt":
    # Windows 独立预览、交接和 CLI 共用同一套目录规则和只读句柄。
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))
    try:
        from frclyo import _windows_reader, config as _config
    finally:
        sys.path.pop(0)
else:
    READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    DIR = READ | os.O_DIRECTORY


@contextlib.contextmanager
def directory(path):
    """用目录描述符逐段进入规范路径。既不解析链接，也不创建目录。"""
    if os.name == "nt":
        with _windows_reader.directory(path) as held:
            yield held
        return
    parts = Path(os.path.abspath(path)).parts
    fd = os.open(parts[0], DIR)
    try:
        for part in parts[1:]:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _single_name(name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ValueError("需要单段名称")
    return name


@contextlib.contextmanager
def child_directory(parent, name):
    name = _single_name(name)
    if os.name == "nt":
        with _windows_reader.child_directory(parent, name) as held:
            yield held
        return
    fd = os.open(name, DIR, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def signature(info, limit):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > limit):
        raise ValueError("文件类型或大小不符")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def stat_entry(fd, name):
    name = _single_name(name)
    if os.name == "nt":
        return _windows_reader.stat_entry(fd, name)
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def file_key(fd, name, limit, optional=False):
    try:
        if os.name == "nt":
            return signature(_windows_reader.file_stat(fd, name), limit)
        return signature(stat_entry(fd, name), limit)
    except FileNotFoundError:
        if optional:
            return None
        raise


def read_fixed(fd, name, key, limit):
    """读取固定的单段文件名。核对文件身份和长度，竞争时让上层返回未连接。"""
    name = _single_name(name)
    opened = (_windows_reader.read_fd(fd, name) if os.name == "nt"
              else os.open(name, READ, dir_fd=fd))
    with os.fdopen(opened, "rb") as stream:
        if signature(os.fstat(stream.fileno()), limit) != key:
            raise ValueError("文件已变更")
        data = stream.read(key[2] + 1)
        if len(data) != key[2] or signature(os.fstat(stream.fileno()), limit) != key:
            raise ValueError("文件已变更")
        if file_key(fd, name, limit) != key:
            raise ValueError("文件已替换")
        return data


def fixed_file(path, limit):
    path = Path(path)
    with directory(path.parent) as fd:
        return read_fixed(fd, path.name, file_key(fd, path.name, limit), limit)


def fixed_ps(args, *, capture_output, text, timeout):
    """只允许进程归属核对使用固定命令，禁止 PATH 搜索。"""
    if (not isinstance(args, list) or len(args) != 5 or args[:4] != ["ps", "-o", "command=", "-p"]
            or not isinstance(args[-1], str) or not re.fullmatch(r"[1-9][0-9]{0,9}", args[-1])
            or int(args[-1]) > 2147483647 or capture_output is not True
            or text is not True or timeout != 3):
        raise ValueError("无效的进程查询")
    return subprocess.run(["/bin/ps", "-o", "command=", "-p", args[-1]],
                          capture_output=True, text=True, timeout=3)


def proc_alive(pid, task=None, rnd=None, worker=None):
    """单参数保留旧探测。轮次探测还要核对脚本后两个位置参数，信息不足返回未知。"""
    # Windows 的 kill(pid, 0) 会终止目标，且仅有 PID 不足以证明本轮仍在执行。
    if os.name == "nt":
        return None
    if type(pid) is not int or not 0 < pid <= 2147483647:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except Exception:
        return False
    try:
        result = fixed_ps(["ps", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True, timeout=3)
        if result.returncode or not result.stdout.strip():
            return None
    except Exception:
        # 无法核对时不能因为 PID 存在就认定本轮活跃，也不能断言工人中断。
        return None
    return logic.worker_matches(result.stdout.strip(), task, rnd, worker)


def _path(value, field):
    """路径规范成绝对路径，拒绝会破坏 shell/沙箱配置的控制字符。"""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError("配置路径无效：" + field)
    return str(Path(value).expanduser().absolute())


def local_root(framework=None):
    """唯一根目录来自环境；规范别名，避免权限规则使用两种路径。"""
    if os.name == "nt":
        return _config.root_dir()
    root = Path(_path(os.environ.get("FRCLYO_HOME", "~/AgentWork"), "FRCLYO_HOME")).resolve()
    forbidden = (Path.home() / "Desktop", Path.home() / "Documents",
                 Path.home() / "Library/Mobile Documents", Path.home() / "Library/CloudStorage")
    if (root / ".git").exists() or any(root.is_relative_to(p.resolve()) for p in forbidden):
        raise ValueError("根目录不能是 git 仓库，也不能位于桌面、文稿或云盘目录")
    return root


def disable_background():
    os.environ["BOARD_NO_BACKGROUND"] = "1"
    os.environ["BOARD_BALANCE"] = "0"


class _Board:
    """向数据层提供原先使用的计算接口。进程探针可在单个实例上替换。"""
    proc_alive = staticmethod(proc_alive)
    worker_matches = staticmethod(logic.worker_matches)
    parse_iso = staticmethod(logic.parse_iso)
    panel_number = staticmethod(logic.panel_number)
    panel_timestamp = staticmethod(logic.panel_timestamp)
    read_ledger = staticmethod(logic.read_ledger)
    load_round = staticmethod(logic.load_round)
    round_order = staticmethod(logic.round_order)
    current_round = staticmethod(logic.current_round)
    build_tasks = staticmethod(logic.build_tasks)
    task_status = staticmethod(logic.task_status)
    now = staticmethod(time.time)
    VERDICT_TEXT = logic.VERDICT_TEXT


class Candidate:
    """一次前台预览对应一个串行读取实例。"""

    def __init__(self, framework=None):
        disable_background()
        self.ledger = _task_ledger
        self.activity = Activity(directory, signature)
        self.limit = self.activity.execution.RESULT_LIMIT
        self.board = _Board()

    def bind_root(self, root):
        self.activity.bind_root(root)

    def cards(self, data):
        return self.board.read_ledger(data)

    def round(self, task, name, folder, info, receipt, *, eligible=False):
        probe = None
        if eligible and receipt is None and isinstance(info, dict):
            pid = info.get("进程号")
            if (type(pid) is int and 0 < pid <= 2147483647
                    and self.activity.formal(task, name, info.get("工人"))):
                probe = self.board.proc_alive
        return self.board.load_round(task, name, str(folder), info, receipt, probe)

    def merge(self, cards, rounds, perf):
        return self.board.build_tasks(cards, rounds, perf)
