"""源自框架 board/activity.py。保留三种机器事件的分类、配对、时效与有界尾窗。

串行入口按实例保存捕获根、历史预算与缓存。只留受限摘要和时间指纹，
不缓存事件正文，不执行命令。路径和限额取自 bin/frclyo/execution.py。
"""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import time
from typing import NamedTuple

import _task_ledger as ledger


# 一律从固定词表取显示内容。即使看似普通的文件名也可能是参数或密钥，不按扩展名放行。
WORKERS = ("codex", "opencode", "agy", "local")
FILES = frozenset("""
    index.html index.js index.ts index.tsx style.css styles.css script.js
    main.py main.js main.ts main.go main.rs main.swift App.swift App.vue App.tsx
    app.py app.js server.py server.js board.py activity.py execution.py
    test_board.py test_board_activity.py test_activity.py test_activity_flush.py
""".split())
FRESH = 90


def formal(task, rnd, worker):
    """只认账本正式编号和数字轮次。工人不能作为任意目录名。"""
    return (worker in WORKERS and isinstance(task, str) and task.isascii()
            and ledger.TASK_ID.fullmatch(task) is not None and isinstance(rnd, str)
            and re.fullmatch(r"r[0-9]+", rnd) is not None)


def _file(path):
    # 只接受单一、静态、普通的文件操作数。拒绝 URL、选项、隐藏目录及变量展开。
    if not isinstance(path, str) or len(path) > 1024 or not re.fullmatch(
            r"(?:/|\./)?(?:[\w][\w.-]*/)*[\w.]+", path):
        return ""
    name = path.rsplit("/", 1)[-1]
    return " " + name if name in FILES else ""


# 只匹配独立的静态词。带引号的词整体消耗，转义、展开、注释和复合语法不参与分类。
_WORD = r"""(?:[\w./,:+=%@-]+|'[^'\r\n]*'|"[^"\\$`\r\n]*")"""
_SIMPLE = re.compile(rf"({_WORD}(?:[ \t]+{_WORD})*)(?:[ \t]*>>?[ \t]*({_WORD}))?")
_SHELL = re.compile(r"""(?:[\w./-]+/)?(?:zsh|bash|sh)[ \t]+-l?c[ \t]+(?:'[^']*'|"(?:[^"\\$`]|\\.)*")""")


def _redirect(path):
    # 只认静态的普通路径。显示具体对象仍需通过同一份基名白名单。
    if path.startswith(("/dev/", "-")) or not re.fullmatch(r"(?:/|\./)?(?:[\w.-]+/)*[\w.-]+", path):
        return "运行命令"
    name = _file(path)
    return "修改" + name if name else "写入文件"


def _command(command):
    """语法只用于分类，绝不解释执行。复杂脚本最多说明运行了一条命令。"""
    if not isinstance(command, str) or not command.strip():
        return ""
    generic = "运行命令"
    if len(command) > 8192:
        return generic
    command = command.strip(" \t")
    if _SHELL.fullmatch(command):
        # 只拆一层完整的 shell 包装，内部命令必须另行检查引号和操作符。
        command = shlex.split(command)[2].strip(" \t")
    if "\n" in command:
        # 保留原有带引号的单一 cat 文档。结束符须独占末行，不接受后续命令。
        header, *body = command.rstrip("\n").split("\n")
        doc = re.fullmatch(r"""cat[ \t]*>>?[ \t]*([\w./-]+)[ \t]*<<[ \t]*(['"])(\w+)\2""", header)
        if doc and body and body[-1] == doc[3] and doc[3] not in body[:-1]:
            return _redirect(doc[1])
        return generic
    match = _SIMPLE.fullmatch(command)
    if not match:
        return generic
    # 简单路径无需逐字符拆词。匹配后的引号完整，去引号不能产生新的操作符。
    args = shlex.split(match[1]) if "'" in match[1] or '"' in match[1] else match[1].split()
    tool, rest = args[0].rsplit("/", 1)[-1], args[1:]
    if match[2]:
        # 单独的数字紧挨操作符可能指定其他描述符，按复杂命令处理。
        if command[match.end(1)] == ">" and re.search(r"[ \t][0-9]+$", match[1]):
            return generic
        if tool in ("echo", "printf", "cat"):
            return _redirect(shlex.split(match[2])[0])
        return generic
    if ">" in command or "<" in command:
        return generic
    if tool in ("apply_patch", "patch", "tee", "touch", "cp", "mv"):
        return "修改文件"
    if tool in ("rg", "grep", "egrep", "ag", "git-grep"):
        return "搜索代码"
    if tool in ("find", "fd", "locate"):
        return "查找文件"
    if tool in ("ls", "tree", "pwd"):
        return "查看目录"
    if tool == "sed" and any(x.startswith("-i") for x in rest):
        return "修改文件"
    if tool in ("cat", "head", "tail", "less", "more", "sed", "nl"):
        # 带选项时只认参数边界清楚的几种形式；搜索词和 sed 程序不作为文件名。
        simple = ((tool != "sed" and len(rest) == 1)
                  or (tool in ("head", "tail") and len(rest) == 3 and rest[0] == "-n" and rest[1].isdigit())
                  or (tool == "sed" and len(rest) == 3 and rest[0] == "-n" and re.fullmatch(r"[0-9,$]+p", rest[1])))
        name = _file(rest[-1]) if simple else ""
        return "读取" + name if name else "读取文件"
    if tool in ("pytest", "py.test", "jest", "vitest", "swift-test", "ctest"):
        return "运行测试"
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", tool):
        while rest and rest[0] in ("-B", "-I", "-u", "-s", "-S"):
            rest = rest[1:]
        if rest[:1] == ["-m"] and len(rest) > 1:
            if rest[1] in ("unittest", "pytest"):
                return "运行测试"
            if rest[1] in ("py_compile", "compileall", "mypy", "ruff"):
                return "检查代码"
            if rest[1] == "playwright":
                return "检查浏览器"
        if rest and re.fullmatch(r"(?:.*/)?(?:test(?:_[\w-]+)?|run_all)\.py", rest[0]):
            return "运行测试"
    if tool in ("npm", "npx", "yarn", "pnpm", "make", "go", "cargo", "swift", "node", "xcodebuild"):
        if rest[:1] == ["run"]:
            rest = rest[1:]
        if rest and rest[0] in ("test", "--test", "jest", "vitest", "check:test"):
            return "运行测试"
        if rest and rest[0] in ("lint", "check", "typecheck"):
            return "检查代码"
        if rest and rest[0] == "playwright":
            return "检查浏览器"
    if tool in ("playwright", "chromium", "chrome", "safaridriver", "agent-browser") or (
            tool == "open" and rest[:1] == ["-a"] and len(rest) > 1 and rest[1] in ("Safari", "Google Chrome", "Firefox")):
        return "检查浏览器"
    if tool in ("curl", "wget"):
        return "请求网页"
    if tool == "git" and rest and rest[0] in ("status", "diff", "show", "log"):
        return "检查改动"
    if tool in ("diff", "cmp", "stat", "wc", "file", "shasum", "sha256sum"):
        return "检查文件"
    if tool in ("eslint", "ruff", "mypy", "tsc", "swiftc") or (tool == "node" and rest[:1] == ["--check"]) or (
            tool in ("sh", "bash", "zsh") and rest[:1] == ["-n"]):
        return "检查代码"
    return generic


def _timestamp(value):
    """秒、毫秒及带时区的时间可比较。缺失、非法或非有限数字不能借当前时间补齐。"""
    if type(value) in (int, float) and 0 < value < 10**14 and math.isfinite(value):
        return value / 1000 if value >= 10**11 else value
    if isinstance(value, str) and 0 < len(value) <= 48:
        try:
            dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            if dt.tzinfo:
                return dt.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _id(value):
    # 调用标识只在单次解析中配对，绝不带到摘要里。
    if isinstance(value, str) and 0 < len(value) <= 256:
        return value
    if type(value) is int and 0 <= value < 2**63:
        return value
    return None


class Event(NamedTuple):
    ident: object
    action: str
    phase: str
    stamp: object
    # 无变更证据的失败只能关闭已知动作，不能单独新增一步。
    close_only: bool = False


def _codex(event):
    kind = event.get("type")
    if kind not in ("item.started", "item.completed", "item.failed"):
        return None
    item = _obj(event.get("item"))
    typ = item.get("type")
    status, code = item.get("status"), item.get("exit_code")
    # 先辨别明确失败，失败的变更可能连目标列表都没有。
    failed = (kind == "item.failed" or status in ("failed", "error", "declined", "cancelled")
              or (type(code) is int and code != 0))
    ident = _id(item.get("id"))
    close_only = False
    if typ == "command_execution":
        action = _command(item.get("command"))
    elif typ == "file_change":
        # 先验证变更证据，再决定能否显示文件名。空项、空路径不能算一次修改。
        changes = item.get("changes")
        if not isinstance(changes, list):
            changes = []
        paths = [c["path"] for c in changes if isinstance(c, dict) and isinstance(c.get("path"), str)
                 and c["path"].strip() and "\0" not in c["path"]
                 and ("kind" not in c or c["kind"] in ("add", "update", "delete"))]
        if not paths and not (failed and ident is not None):
            return None
        # 同号命令不是同一项变更。失败不展示对象，也不声称已经写入。
        if ident is not None:
            ident = ("变更", ident)
        if failed:
            close_only = not paths
            action = "尝试修改文件"
        else:
            name = _file(paths[0]) if len(changes) == 1 else ""
            action = "修改" + name if name else "修改文件"
    elif typ == "web_search":
        action = "查网页资料"
    elif typ == "browser_use" or (typ == "mcp_tool_call" and item.get("server") in ("playwright", "browser", "chrome-devtools")):
        action = "检查浏览器"
    else:
        return None
    # 失败信号优先；有明确终态的记录不会被当成新开始。
    if failed:
        phase = "失败"
    elif kind == "item.completed" or status == "completed" or type(code) is int:
        phase = "完成"
    elif status in (None, "in_progress", "running"):
        phase = "进行中"
    else:
        return None
    return Event(ident, action, phase, event.get("timestamp", item.get("timestamp")), close_only)


def _opencode(event):
    if event.get("type") != "tool_use":
        return None
    part = _obj(event.get("part"))
    tool, state = part.get("tool"), _obj(part.get("state"))
    phase = {"running": "进行中", "completed": "完成", "error": "失败", "failed": "失败"}.get(state.get("status"))
    if not phase:
        return None
    ident = _id(part.get("callID", part.get("id")))
    inp = _obj(state.get("input"))
    if tool in ("read", "edit", "write"):
        name = _file(inp.get("filePath"))
        action = ("读取" if tool == "read" else "修改") + (name or "文件")
    elif tool == "bash":
        action = _command(inp.get("command"))
        # 部分工具正常返回，但其中的测试进程退出码非零。
        code = _obj(state.get("metadata")).get("exit")
        if phase == "完成" and type(code) is int and code != 0:
            phase = "失败"
    else:
        action = {"glob": "查找文件", "grep": "搜索代码", "list": "查看目录", "todowrite": "更新待办",
                  "webfetch": "查网页资料", "websearch": "查网页资料", "apply_patch": "修改文件",
                  "multiedit": "修改文件", "browser": "检查浏览器"}.get(tool)
        if not action:
            # 旧扩展工具也会仅有完成记录。名称只用于确认非空，绝不带出名称和正文。
            if not isinstance(tool, str) or not tool.strip():
                return None
            action = "调用工具"
    stamp = _obj(state.get("time")).get("start" if phase == "进行中" else "end")
    return Event(ident, action, phase, stamp if stamp is not None else event.get("timestamp"))


def _agy(event):
    # 随框架提供的 step_update 只证实工具阶段，没有可信工具名或文件参数。
    step = _obj(event.get("step_update"))
    if event.get("event") == "step_update" and step.get("step_type") == "tool":
        phase = {"ACTIVE": "进行中", "DONE": "完成", "ERROR": "失败"}.get(step.get("state"))
        if phase:
            return Event(_id(step.get("step_index")), "调用工具", phase, event.get("timestamp"))
    return None


# 只扫有界尾部，不按日志长度分配内存。截断后看不全的步骤数留空。
WINDOW = 512 * 1024
MAX_LINES = 4096
MAX_LINE = 128 * 1024
HISTORY_BYTES = 8 * 1024 ** 2


def _bad_number(_):
    # 标准库默认接受 NaN 和 Infinity，不能把这种非 JSON 行当作活动。
    raise ValueError()


class Summary(NamedTuple):
    action: str = ""
    phase: str = "未知"
    at: object = None
    steps: object = 0


def _parse(worker, data, offset, mtime, previous, shrunk, now, deadline, lost_prefix=False):
    """只消费换行已落盘的记录。以调用标识合并开始和结束，再按动作时间选择。"""
    if worker == "local":
        return Summary(steps=None), {}
    parse = {"codex": _codex, "opencode": _opencode, "agy": _agy}[worker]
    seen = {}
    # 起点多读一字节；窗口从行中开始时丢弃残片，不能把嵌套文本当成顶层事件。
    if offset:
        cut = data.find(b"\n") + 1
        if not cut:
            return Summary(steps=None), seen
        data, offset = data[cut:], offset + cut
    lines = data.rsplit(b"\n", MAX_LINES + 1)
    partial = lines.pop()
    if len(lines) > MAX_LINES:
        offset += len(lines.pop(0)) + 1
    truncated = bool(offset)
    operations = {}
    stopped = -1
    anonymous_start = False
    extension_seen = anonymous_extension = False
    open_ids = set()
    for index, line in enumerate(lines):
        if time.monotonic() >= deadline:
            raise TimeoutError()
        position = offset
        offset += len(line) + 1
        if len(line) > MAX_LINE:
            # 大结果可能恰好是配对结束；不能继续声称前面的工具仍在工作。
            stopped, truncated = index, True
            continue
        try:
            event = json.loads(line.decode("utf-8"), parse_constant=_bad_number)
            if not isinstance(event, dict):
                continue
            if ((worker == "codex" and event.get("type") in ("turn.completed", "turn.failed"))
                    or (worker == "agy" and event.get("event") == "result")
                    or (worker == "opencode" and event.get("type") == "step_finish")):
                stopped = index
                continue
            entry = parse(event)
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue
        if not entry:
            continue
        ident, action, phase, stamp, close_only = entry
        key = ident if ident is not None else ("行", index)
        # 孤立的空失败既不计步，也不能关闭其他正在进行的操作。
        if close_only and key not in operations:
            continue
        # 单次无号完成可计一步。再遇扩展通知时，缺号的一条可能是同一调用的重发。
        if worker == "opencode" and action == "调用工具":
            if anonymous_extension or (ident is None and (extension_seen or phase != "完成")):
                truncated = True
            extension_seen = True
            anonymous_extension = anonymous_extension or ident is None
        if key in operations:
            _, prior = operations[key]
            if phase == "进行中" or prior.phase != "进行中":
                continue  # 重复通知、迟到的开始都不能重新激活动作。
            action = action or prior.action
            open_ids.discard(key)
        elif phase != "进行中" and (anonymous_start or (ident is None and open_ids)):
            # 开始或结束缺少标识时不能断定是两步，也不能让一个可能已结束的操作继续显示正在。
            truncated, stopped = True, index
        if not action:
            continue
        if phase == "进行中":
            if ident is None:
                if anonymous_start:
                    truncated = True
                anonymous_start = True
            else:
                open_ids.add(key)
        # 排序前冻结首次可证时间。文件变短时，删除后缀的时间不能归给留下的行。
        at = _timestamp(stamp)
        inferred = stamp is None and worker == "codex" and index == len(lines) - 1 and not partial
        if inferred and not shrunk:
            at = mtime
        # 开始即使被同号结束盖掉也保留指纹，截短后降为历史。追加噪声或时钟
        # 追上未来值都不能恢复旧行的时效。只留本次有限窗口内的指纹和核对过的时间。
        marker = hashlib.sha256(position.to_bytes(8, "big") + line).digest()
        # 截短后重新露出的旧开始可能已经结束。记住本次降级，追加噪声也不能让它转鲜。
        if lost_prefix and phase == "进行中":
            at = None
        elif marker in previous:
            at = None if shrunk else previous[marker]
        if at is not None and not 0 < at <= now:
            at = None
        if phase == "进行中" or inferred or marker in previous or (stamp is not None and at is None):
            seen[marker] = at
        operations[key] = (index, Summary(action, phase, at))

    steps = None if truncated else len(operations)
    if not operations:
        return Summary(steps=steps), seen
    # 无法比较时间时遵从流顺序。已结束的操作只保留结束记录，不能因时钟回退复活。
    index, last = max(operations.values(), key=lambda pair: pair[0])
    if last.at is not None:
        index, last = max(operations.values(), key=lambda pair: (pair[1].at or 0, pair[0]))
    if last.phase == "进行中" and index <= stopped:
        last = last._replace(phase="历史")
    return last._replace(steps=steps), seen


class Execution:
    """仅保留读取限额与控制目录布局。拒绝未经绑定的根和非正式轮次。"""
    RESULT_LIMIT = 16 * 1024 * 1024
    LOG_LIMIT = 64 * 1024 * 1024

    def __init__(self, directory, root=None):
        self.directory = directory
        self.root = root

    def capture_directory(self, worker, run):
        if self.root is None:
            raise ValueError("未绑定工作区")
        relative = Path(run).absolute().relative_to(self.root / "交付")
        if len(relative.parts) != 2 or not formal(*relative.parts, worker):
            raise ValueError("无效轮次目录")
        return self.root / "运行时/控制" / worker / relative


class Activity:
    FRESH = FRESH
    WINDOW = WINDOW
    MAX_LINE = MAX_LINE
    MAX_LINES = MAX_LINES
    HISTORY_BYTES = HISTORY_BYTES
    WORKERS = WORKERS
    formal = staticmethod(formal)
    _command = staticmethod(_command)
    _parse = staticmethod(_parse)

    def __init__(self, directory, signature):
        self._file_signature = signature
        self.execution = Execution(directory)
        self._CACHE = OrderedDict()
        self._remaining = None

    def bind_root(self, root):
        root = Path(root).absolute()
        if self.execution.root != root:
            self._CACHE.clear()
            self.execution = Execution(self.execution.directory, root)

    @contextmanager
    def history_budget(self):
        previous = self._remaining
        self._remaining = self.HISTORY_BYTES
        try:
            yield
        finally:
            self._remaining = previous

    def reserve_history(self, size, *, refresh=False):
        if self._remaining is not None:
            if size > self._remaining and not refresh:
                return False
            self._remaining = max(0, self._remaining - size)
        return True

    def _signature(self, info):
        return self._file_signature(info, self.execution.LOG_LIMIT)

    def _snapshot(self, parent, key, now, deadline):
        """目录逐段钉住，拒绝链接和特殊文件；读后复核文件身份，写入竞争时留空待下轮。"""
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with self.execution.directory(parent) as directory:
            fd = os.open("events.jsonl", flags, dir_fd=directory)
            try:
                info = os.fstat(fd)
                signature = self._signature(info)
                hit = self._CACHE.get(key)
                if hit and hit[0] == signature:
                    return hit[1]
                start = max(0, info.st_size - self.WINDOW - 1)
                # 连边界字节一起预留。余额不足时不读残窗、不写缓存，后续轮询可继续补齐。
                size = info.st_size - start
                if not self.reserve_history(size):
                    return Summary(steps=None)
                data = os.pread(fd, size, start)
                if len(data) != size or self._signature(os.fstat(fd)) != signature:
                    raise ValueError()
            finally:
                os.close(fd)
        # 换文件后独立计时，同一文件重读时仅比较同位置、同内容的记录。
        same_file = hit is not None and hit[0][:2] == signature[:2]
        previous = hit[2] if same_file else {}
        shrunk = same_file and info.st_size < hit[0][2]
        # 上次尾窗不完整时，已滑出窗口的前缀无法靠行指纹核实。新追加的行仍独立取时。
        lost_prefix = shrunk and hit[1].steps is None
        # 只有专用捕获的末行可借首次观察的写入时间，交付副本的写入时间仅供签名核对。
        mtime = info.st_mtime if key[-1] == "捕获" else None
        result, seen = self._parse(key[0], data, start, mtime, previous, shrunk, now, deadline, lost_prefix)
        with self.execution.directory(parent) as directory:
            if self._signature(os.stat("events.jsonl", dir_fd=directory, follow_symlinks=False)) != signature:
                raise ValueError()
        self._CACHE[key] = signature, result, seen
        self._CACHE.move_to_end(key)
        while len(self._CACHE) > 256:
            self._CACHE.popitem(last=False)
        return result

    def _read(self, row, deliver, live, now, deadline):
        """读取入口只接受已核对的正式轮次。仅旧捕获缺失时兼容交付事件，终态只读交付。"""
        task, rnd, worker = row["任务"], row["轮次"], row["工人"]
        # 本地模型只上报运行信息及回执，不从模型正文推断动作。Windows 不读取 POSIX 捕获日志。
        if worker == "local" or os.name == "nt":
            return Summary(steps=None)
        if not self.formal(task, rnd, worker) or time.monotonic() >= deadline:
            return Summary(steps=None)
        if self.execution.root is None or Path(deliver).absolute() != self.execution.root / "交付":
            return Summary(steps=None)
        run = Path(deliver) / task / rnd
        if str(run) != row["目录"] or row.get("_漏读"):
            return Summary(steps=None)
        key = (worker, task, rnd)
        if live:
            if row["状态"] != "running" or not row.get("_活跃") or row.get("需输入"):
                return Summary(steps=None)
            control = self.execution.capture_directory(worker, run)
            capture_key = key + ("捕获",)
            try:
                return self._snapshot(control, capture_key, now, deadline)
            except FileNotFoundError:
                # 已确认过专用捕获的轮次丢失文件时，不能让旧交付动作“复活”。
                if capture_key in self._CACHE:
                    return Summary(steps=None)
        return self._snapshot(run, key + ("交付",), now, deadline)

    def describe(self, row, deliver, now, deadline, live=False):
        """状态接口唯一出口。即使读取失败，私有文件名、原文和异常也不进入页面或日志。"""
        try:
            result = self._read(row, deliver, live, now, min(deadline, time.monotonic() + 0.075))
        except FileNotFoundError:
            result = Summary()
        except Exception:
            result = Summary(steps=None)
        action, phase, at = result.action, result.phase, result.at
        if not action:
            return dict(最近一步="暂无活动记录", 最近一步时间=None, 阶段="未知", 步数=result.steps)
        if at is not None and not 0 < at <= now:
            at = None
        if phase == "失败":
            action += "（未通过）" if action == "运行测试" else "（失败）"
        if not live or at is None or now - at >= self.FRESH or phase == "历史":
            phase, text = "历史", "上次活动 · " + action
        elif phase == "进行中":
            text = "正在" + action
        elif phase == "完成" and action.startswith("读取"):
            text = "刚读完" + action[2:]
        else:
            text = "刚" + action
        return dict(最近一步=text, 最近一步时间=at, 阶段=phase, 步数=result.steps)
