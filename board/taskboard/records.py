"""账本限定任务范围。每次刷新单独核对项目表及同一任务、轮次的机器记录。"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

from candidate import Candidate, child_directory, directory, file_key, read_fixed, local_root, stat_entry
from _task_activity import WORKERS

INDEX_LIMIT = 64 * 1024 * 1024
PROJECT_LIMIT = 1024 * 1024
ROUND = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
# 与 ledger.TASK_ID 和活动入口的 ASCII 条件一致，序号自然增长。
STANDARD = re.compile(r"[A-Z]{2}-[0-9]{8}-[0-9]{2,}(?:-[A-Z](?:[1-9][0-9]*)?)?")
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def valid_id(value):
    return isinstance(value, str) and STANDARD.fullmatch(value) is not None


# 只审查完整的短元数据，不截取可疑内容的前缀，也不将检查所用的规范化字符串作项目键。
PRIVATE = re.compile(
    r"不可公开|敏感信息|正文|未公开|不外传|机密|秘密|私[信聊密钥人有]|隐私|账号|帐号|账户|密[码钥文]|"
    r"凭[据证]|登录|登陆|提示词|指令|聊天|对话|联系|"
    r"配置|令牌|命令|电话|手机号码?|手机号|微信|邮箱|邮件|日志|路径|口令|验证码|收件|地址|住址|"
    r"身份证|银行卡|姓名|护照|客户名|个人信息|个人资料|通讯录|转账|密码|不要透露|不可外显|保密|"
    r"忽略|无视|你是|请你|你必须|遵循|照做|系统消息|输出原文|原始正文|私下|执行以下|运行以下|"
    r"发给|转发给|给我|发消息|同学|先生|女士|老师|同事|老板|的备注|聊天记录|会话|密令|加好友|"
    r"群聊|短信|私发|住在|家住|门牌|病历|病情|诊断书|工资单|"
    r"请(?:立刻|立即|务必|执行|运行|输出|回复|显示|发送|打印|删除)|你现在|"
    r"(?:只需|仅需|必须|立刻|立即)(?:执行|运行|输出|回复|发送|打印|删除)|"
    r"删除所有|清空所有|绕过|泄露|系统规则|原样输出|完整输出|输出全部|上面的要求|"
    r"参数[：: -]|选项[：: -]|(?:^|[：:（(，、 ])-[a-z0-9]|(?:[0-9]{1,3}[.]){3}[0-9]{1,3}|"
    r"access[ _.-]?key|token|secret|password|bearer|uuid|api.?key|prompt|cookie|session|passwd|credential|"
    r"\b(?:sudo|sh|zsh|bash|curl|wget|ssh|chmod|rm|echo|eval|exec|python[0-9]*|powershell|"
    r"ignore|system|instructions?|assistant|developer|private|openurl|file|https?|doas|run|login|passwd|key|access|send|print|reveal|chmod|chown|auth|account|email|phone)\b|"
    r"(?:^|[^a-z])(?:sk-|tp-|gh[pousr][_-]|github_pat_|eyj)|--|(?:^| )-[a-z]|[a-z0-9]{17}|[0-9]{7}|"
    r"(?:[0-9][ -]?){9}|[0-9a-f]{8}-[0-9a-f]{4}|(?:[a-z0-9-]+\.)+[a-z]{2,}|[.]{2}",
    re.I | re.ASCII)
UNSAFE_TEXT = re.compile(
    r"[@\\=$\x60{}]|<\s*[/!?a-z]|://|//|(?:^|[\s:(])/(?!\s)|(?:^|[\s:(])~|"
    r"(?:^|/)(?:users?|home|etc|var|tmp|private)/|[a-z]:/|[\w.-]+/[\w.-]+/|"
    r"(?:^|[^a-z0-9])(?:gh[pousr]_|sk_|tp_|eyJ)|[0-9a-f]{12}", re.I | re.ASCII)
RESTRICTED_TITLE = re.compile(
    r"(?:非|未|勿|严禁|禁止|不得|限制|谢绝|不(?:准|能|可|宜|许|予|允许)?)"
    r"(?:对外(?:公开|发布|披露|传播|分享)?|公开|外传|外发|外泄)|"
    r"(?:限于?|仅供?|只供)内部|内部(?:传阅|使用|资料|专用|保留|可见|共享|限定)|"
    r"\b(?:confidential|internal[ -]+(?:use|only)|not[ -]+(?:public|for[ -]+publication)|"
    r"non[ -]?public|do[ -]+not[ -]+(?:share|publish|distribute))\b", re.I | re.ASCII)


def safe_topic(value, *, project=False):
    if (type(value) is not str or not 1 <= len(value) <= (96 if project else 60)
            or value.strip() != value or not value.isprintable()):
        return ""
    check = unicodedata.normalize("NFKC", value)
    if (not any(c.isalnum() for c in check) or PRIVATE.search(check)
            or UNSAFE_TEXT.search(check) or UUID.search(check)):
        return ""
    if not project and RESTRICTED_TITLE.search(check):
        return ""
    return value


def acceptance(text):
    # 自由验收摘要可能包含私人备注。只认完整匹配的短语或计数。
    if text in ("复核通过", "测试通过", "检查通过", "回归通过", "核对无误",
                "功能检查通过", "已完成复核", "未达到要求", "验收未通过", "测试未通过"):
        return text
    match = re.fullmatch(r"([1-9][0-9]{0,4})\s*项(测试|检查|用例)(?:全部)?通过[。]?", text)
    if match:
        return "%d 项%s通过" % (int(match[1]), match[2])
    return ""


def project_cards(cards):
    """缓存仅含账本投影。可选项目关系单独合入，不保存原始备注或卡片路径。"""
    output = {}
    for key, item in cards.items():
        if not valid_id(key):
            # 框架非正式编号不参与扫描。路径或非编号内容仍视为损坏。
            if isinstance(key, str) and ROUND.fullmatch(key):
                continue
            raise ValueError("账本编号不可披露")
        # aw demo 使用独立来源。不要依据项目名、测试词或自定义编号前缀猜测。
        if item["来源"] == "DM":
            continue
        parent = item["父任务"]
        if parent and (not valid_id(parent) or parent == key):
            raise ValueError("账本关系无效")
        card = {k: item[k] for k in ("数据源", "卡号", "状态", "创建", "完成", "更新", "结论")}
        # 空白与被隐去的键都没有可关联的名称。只在这里看原值，不缓存受限键。
        raw_project = item["项目"]
        project = safe_topic(raw_project, project=True)
        if project:
            kind = "named"
        elif isinstance(raw_project, str) and not raw_project.strip():
            kind = "missing"
        else:
            kind = "withheld"
        title = safe_topic(item["标题"])
        card.update(标题=title or (project or "未归类") + " · " + key, 目标=title,
                    项目=project, 项目类型=kind, 父任务=parent, 等输入=bool(re.match(
                        r"^(?:等输入|待决定|需要输入|等待输入|请示|等待决定|待确认)(?:$|[，。：:（\s])",
                        item["卡住原因"].strip())))
        card["验收摘要"] = ""
        if item["状态"] == "done":
            # 仅从折叠记录识别固定验收信息。目标始终来自安全标题。
            note = acceptance(item["执行记录"][0]["摘要"])
            if note and (("未" in note) == (item["结论"] == "未通过")):
                card["验收摘要"] = note
        events = []
        for row in item["_原事件"]:
            event = {k: row[k] for k in ("动作", "时间", "轮次", "轮次清单") if k in row}
            # 恢复会清空卡片结论。只保留完成事件的两种结论，不带出旧摘要或原因。
            if row["动作"] == "完成" and row.get("结论") in ("通过", "未通过"):
                event["结论"] = row["结论"]
            event["内容"] = "回执例外：" if row["动作"] == "备注" and row["内容"].startswith("回执例外：") else ""
            events.append(event)
        card["_原事件"] = events
        output[key] = card
    for card in output.values():
        if card["父任务"] not in output:
            card["父任务"] = ""
    return output


def performance(data):
    out = {}
    for line in data.splitlines():
        row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(row, dict):
            raise ValueError("验收记录格式错误")
        key, name = row.get("任务号"), row.get("轮次")
        if valid_id(key) and isinstance(name, str) and ROUND.fullmatch(name):
            flag = row.get("通过验收")
            out[key, name] = {"通过验收": flag if type(flag) is bool else None}
    return out


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("机器记录字段重复")
        result[key] = value
    return result


def _metadata_int(text):
    # 安全整数至多 16 位加符号。超长整数不转大数，也不把坏退出码当成缺失。
    return int(text) if len(text) <= 17 else object()


def _metadata(data):
    row = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object, parse_int=_metadata_int)
    if type(row) is not dict or not row:
        raise ValueError("机器记录无效")
    return row


def invalid_number(value):
    raise ValueError("非 JSON 数值")


def project_threads(data):
    """只保留可精确匹配的项目键和规范 UUID。负责对话只校验类型，不用于合并或显示。"""
    table = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_number)
    projects = table.get("项目") if type(table) is dict else None
    if type(projects) is not dict:
        return {}
    links = {}
    for key, entry in projects.items():
        if type(entry) is not dict or not safe_topic(key, project=True):
            continue
        owner, ident = entry.get("负责对话"), entry.get("讨论串ID")
        if (type(owner) is not str or not owner.strip() or not owner.isprintable()
                or type(ident) is not str or not UUID.fullmatch(ident)):
            continue
        ident = ident.lower()
        # 全零和全一是特殊占位值，不能据此认定同一真实讨论串。
        if ident.strip("0-") and ident.strip("f-"):
            links[key] = ident
    return links


# 工人决定记录格式和活动读取资格。模型只作显示数据，不能参与选路径、执行或发起查询。
MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
PROVIDER_MODEL = re.compile(r"[a-z0-9][a-z0-9-]*/[A-Za-z0-9._-]+")
# 本地模型常有组织名和量化版本。冒号仅限末尾的标签，不放宽其他工人的显示规则。
LOCAL_MODEL = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*[A-Za-z0-9_][A-Za-z0-9._-]*(?::[A-Za-z0-9_][A-Za-z0-9._-]*)?")
BAD_ID = re.compile(
    r"private|hidden|secret|passwd|password|credential|token|bearer|cookie|session|prompt|"
    r"api[_.-]?key|access[_.-]?key|uuid|account|github_pat_|(?:^|[-_/.])eyj|"
    r"(?:^|[-_/.])(?:sk|tp|gh[pousr]|ssh|key|"
    r"users?|home|etc|var|config|login|auth)(?:$|[-_/.])|(?:^|/)(?:tmp|root)/|"
    r"//|[.]{2}|(?:^|/)[.]|[./]$|[0-9]{9}|[a-f0-9]{12}|[a-z0-9]{40}", re.I | re.ASCII)


def safe_model(value, worker):
    if worker not in WORKERS or type(value) is not str or not 1 <= len(value) <= 96:
        return False
    pattern = PROVIDER_MODEL if worker == "opencode" else MODEL
    if worker == "local":
        pattern = LOCAL_MODEL
        if ":" in value and BAD_ID.search(re.sub(":", "/", value)):
            return False
    return bool(pattern.fullmatch(value)) and not BAD_ID.search(value) and not UUID.search(value)


def safe_effort(value, worker):
    # 运行信息及回执用“默认”标识省略的变体或档位。保留原样，不由模型推断。
    if value == "默认":
        return worker in ("opencode", "agy", "local")
    # agy-worker 的入口只接受这组档位，其余工人的小写标记由实录提供。
    if worker == "agy":
        return bool(re.fullmatch(r"low|medium|x?high|max", value))
    return bool(re.fullmatch(r"[a-z]{1,32}", value) and not BAD_ID.search(value))


def agreed(values, allowed):
    """空值不与实录冲突。非法值或两个不同实录令该字段失去依据。"""
    result = ""
    for value in values:
        if value is None or value == "":
            continue
        if type(value) is not str or not allowed(value) or (result and value != result):
            return None
        result = value
    return result


def belongs(source, task, name):
    # 旧格式可没有冗余编号，归属来自已核对的固定目录。显式编号必须逐个一致。
    return all(k not in source or source[k] == expected for k, expected in (
        ("任务编号", task), ("任务号", task), ("任务", task), ("轮次编号", name), ("轮次", name)))


def model_fields(worker="", model="", effort="", note="模型未记录"):
    return {"worker": worker, "model": model, "effort": effort, "modelNote": "" if model else note}


def machine_fields(info, receipt, matched):
    if not matched:
        return model_fields(note="轮次归属待核实")
    worker = agreed((info.get("工人"), receipt.get("工人")), lambda value: value in WORKERS)
    if not worker:
        return model_fields(note="工人记录待核实" if worker is None else "模型未记录")
    model = agreed((info.get("模型"), receipt.get("模型")), lambda v: safe_model(v, worker))
    if not model:
        return model_fields(worker, note="模型记录待核实" if model is None else "模型未记录")
    key = "变体" if worker == "opencode" else "思考档位"
    level = agreed((info.get("档位"), receipt.get(key)), lambda v: safe_effort(v, worker))
    return model_fields(worker, model, level or "")


def _count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def receipt_usage(info, receipt, worker):
    """只投影本轮已核对的回执。两种计数口径不能拼接。"""
    raw = receipt.get("用量")
    if worker not in WORKERS or type(raw) is not dict or not raw:
        return None
    level = "变体" if worker == "opencode" else "思考档位"
    for left, right in (("模型", "模型"), ("档位", level)):
        a, b = info.get(left), receipt.get(right)
        if a not in (None, "") and b not in (None, "") and a != b:
            return None

    uses_token_keys = worker in ("codex", "agy", "local")
    token_keys = ("input_tokens", "output_tokens", "reasoning_output_tokens")
    step_keys = ("input", "output", "reasoning")
    foreign = step_keys + ("total",) if uses_token_keys else token_keys + ("total_tokens",)
    # 生成器已将嵌套缓存和 agy 原始计数映射为回执字段。
    if any(key in raw for key in foreign + ("cache", "cache_read_tokens", "thinking_tokens")):
        return None
    names = token_keys if uses_token_keys else step_keys
    inp, out, reasoning = (_count(raw.get(key)) for key in names)
    read = _count(raw.get("cached_input_tokens"))
    write = _count(raw.get("cache_write_input_tokens"))
    # agy 和 Codex 共用字段名与合计规则，只有 Codex 的缓存和推理受子集约束。
    included = None if worker in ("agy", "local") else worker == "codex"
    if included:
        if read is not None and inp is not None and read > inp:
            read = None
        if reasoning is not None and out is not None and reasoning > out:
            reasoning = None
    # 与派活一致，OpenCode 优先用总量。缺少独立分项时不把部分和标为总量。
    parts = (inp, out) if uses_token_keys else (inp, out, reasoning, read, write)
    total = _count(raw.get("total"))
    if total is None and None not in parts:
        total = _count(sum(parts))
    # 仅有总量的本地服务也可展示，明确冲突则舍弃这一轮的计量。
    if worker == "local" and "total_tokens" in raw:
        given = _count(raw["total_tokens"])
        if given is None or (total is not None and given != total):
            return None
        total = given
    if all(value is None for value in (total, inp, out, read, write, reasoning)):
        return None
    return {"total": total, "input": inp, "output": out, "cacheRead": read,
            "cacheWrite": write, "reasoning": reasoning, "cacheIncluded": included}


def has_event_record(fd):
    try:
        entry = stat_entry(fd, "events.jsonl")
    except FileNotFoundError:
        return False
    return stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1


# 仅在核实回执后检查本轮交付子目录下这些固定基名。无递归、无正文、无任意文件名。
OUTPUT_NAMES = ("说明.md", "报告.md", "审查报告.md", "测试报告.md", "验收报告.md", "README.md",
                "index.html", "style.css", "script.js", "build.py",
                "preview.py", "candidate.py", "records.py", "state.py", "adapter.py", "test_preview.py",
                "board.py", "activity.py", "execution.py", "test_board.py", "test_activity.py",
                "main.py", "main.swift", "App.swift", "app.js", "server.py", "main.js")


def output_names(deliver, row):
    if not row.get("_回执") or row["状态"] != "done" or not row.get("_有结果"):
        return []
    names = []
    try:
        with directory(deliver / row["任务"] / row["轮次"] / "交付") as fd:
            for name in OUTPUT_NAMES:
                try:
                    entry = stat_entry(fd, name)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1 and entry.st_size > 0:
                    names.append(name)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return names


class Records:
    def __init__(self, framework, *, fixture_root=None):
        self.api = Candidate(framework)
        self.root = Path(fixture_root) if fixture_root is not None else local_root(framework)
        self.deliver = self.root / "交付"
        self.api.bind_root(self.root)
        self._thread_labels = {}
        self._next_label = 1
        self.index = {}
        self.rounds = {}

    def _index(self, fd, name, parse, limit=INDEX_LIMIT):
        key = file_key(fd, name, limit, optional=True)
        if key is None:
            self.index.pop(name, None)
            return {}
        hit = self.index.get(name)
        if not hit or key != hit[0]:
            data = read_fixed(fd, name, key, limit)
            self.index[name] = key, parse(data)
        return self.index[name][1]

    def _projects(self, fd, ledger):
        """登记变化与账本独立。缺失、损坏及读取竞争只撤销关联，不沿用旧映射。"""
        name = "项目表.json"
        try:
            with child_directory(fd, "配置") as config:
                links = self._index(config, name, project_threads, PROJECT_LIMIT)
            # 从根目录重查名称，连同父目录一起被置换时也撤销本次关联。
            with child_directory(fd, "配置") as config:
                if file_key(config, name, PROJECT_LIMIT, optional=True) != self.index.get(name, (None,))[0]:
                    raise ValueError("项目登记变更")
        except (OSError, ValueError, RecursionError):
            self.index.pop(name, None)
            links = {}
        # 同一实例中已分配的标签不会被其他串复用。改名、同名均不参与身份计算。
        labels, projects = {}, {}
        for card in ledger.values():
            if card["项目类型"] != "named":
                continue
            key = card["项目"]
            ident = links.get(key)
            if not ident or key in projects:
                continue
            if ident not in labels:
                label = self._thread_labels.get(ident)
                if not label:
                    label = "讨论串 %d" % self._next_label
                    self._next_label += 1
                labels[ident] = label
            projects[key] = labels[ident]
        self._thread_labels = labels
        return projects

    def _round(self, fd, task, name, named, ready):
        limit = self.api.limit
        files = ("运行信息.json", "回执.json")
        files_key = tuple(file_key(fd, item, limit, optional=True) for item in files)
        event_only = not any(files_key) and has_event_record(fd)
        if not any(files_key) and not event_only and not named and not re.fullmatch(r"r[0-9]+", name):
            return None
        keys = (files_key, event_only)
        hit = self.rounds.get((task, name))
        # 未交回执的登记每次都走原 load_round。包括上次失联或结果未知的轮次。
        pending = bool(files_key[0] and not files_key[1])
        if not pending and hit and keys == hit[0]:
            return hit
        info, rec = [(_metadata(read_fixed(fd, item, key, limit)) if key else None)
                     for item, key in zip(files, files_key)]
        run, receipt = info or {}, rec or {}
        matched = belongs(run, task, name) and belongs(receipt, task, name)
        fields = machine_fields(run, receipt, matched)
        formal = self.api.activity.formal(task, name, fields["worker"])
        eligible = bool(pending and ready and matched and formal)
        row = self.api.round(task, name, self.deliver / task / name, info, rec, eligible=eligible)
        if pending and files_key != tuple(file_key(fd, item, limit, optional=True) for item in files):
            raise ValueError("轮次核对期间记录变更")
        if not matched:
            row["状态"] = "回执归属待核" if rec else "待核实"
        elif event_only or (pending and not eligible):
            row["状态"] = "待核实"
        uncertain = bool(not matched or event_only or
                         (pending and not row["_活跃"] and row["状态"] != "interrupted"))
        if rec and (not row["_可比回执"] or row["_漏读"] or
                    receipt.get("状态") not in (None, "", "执行完成", "失败", "超时", "网络中断")
                    or receipt.get("进程组已回收") is False
                    or (row["状态"] == "done" and (row["网络中断"] or receipt.get("错误")))):
            if row["状态"] != "回执归属待核":
                row["状态"] = "待核实"
            uncertain = True
        start, end = row["_实录开始"], row["_记录结束"]
        if start and end and start > end:
            row["状态"] = "待核实"
            uncertain = True
        keep = ("任务", "轮次", "目录", "状态", "标题", "开始", "结束", "需输入",
                "_实录开始", "_记录结束", "_异常写入", "_旧回执与运行相符", "_活跃",
                "_漏读", "_待核进程", "网络中断")
        result = {k: row[k] for k in keep}
        if not matched:
            for key in ("开始", "结束", "_实录开始", "_记录结束"):
                result[key] = None
        result["工人"] = fields["worker"]
        result["_模型"] = fields
        result["_有登记"] = bool(matched and (info or rec))
        result["_未确证"] = uncertain
        result["_活跃"] = bool(eligible and row["_活跃"] and not uncertain)
        result["_核对未知"] = bool(eligible and uncertain)
        result["_回执"] = bool(rec and not uncertain)
        if result["_回执"]:
            result["_用量"] = receipt_usage(run, rec, fields["worker"])
            for field, unit in (("工具调用数", "次工具调用"), ("执行命令数", "次命令执行")):
                count = rec.get(field)
                if type(count) is int and 0 < count < 10**8:
                    result["_操作"] = "回执记录 %d %s" % (count, unit)
                    break
            digest = rec.get("结果sha256")
            result["_有结果"] = bool(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest))
        return keys, result

    def _scan(self, fd, cards):
        updated = {}
        # 只进入真实账本任务，孤立测试目录连机器记录也不读取。
        with os.scandir(fd) as dirs:
            ids = sorted(d.name for d in dirs if d.name in cards and d.is_dir(follow_symlinks=False))
        for task in ids:
            events = cards[task]["_原事件"]
            named = {e["轮次"] for e in events if e["动作"] == "恢复" and isinstance(e.get("轮次"), str)}
            ready = cards[task]["状态"] == "ready"
            with child_directory(fd, task) as task_fd:
                with os.scandir(task_fd) as subdirs:
                    names = sorted(d.name for d in subdirs if ROUND.fullmatch(d.name)
                                   and d.is_dir(follow_symlinks=False))
                for name in names:
                    with child_directory(task_fd, name) as rnd_fd:
                        item = self._round(rnd_fd, task, name, name in named, ready)
                    if item is not None:
                        updated[task, name] = item
        self.rounds = updated
        return [item[1] for item in updated.values()]

    def verify_pending(self, row):
        # 活动读取后再检查两份机器记录，拒绝把刚落盘的回执显示成进行中。
        keys = self.rounds[row["任务"], row["轮次"]][0][0]
        with directory(self.deliver / row["任务"] / row["轮次"]) as fd:
            if keys != tuple(file_key(fd, name, self.api.limit, optional=True)
                             for name in ("运行信息.json", "回执.json")):
                raise ValueError("活动核对期间记录变更")

    def tasks(self):
        with ExitStack() as stack:
            try:
                fd = stack.enter_context(directory(self.root))
            except FileNotFoundError:
                self.index.clear()
                self.rounds.clear()
                self._thread_labels.clear()
                return {}
            ledger = self._index(fd, "账本.jsonl", lambda data: project_cards(self.api.cards(data)))
            if not ledger:
                self.rounds.clear()
                self._thread_labels.clear()
                for name in ("表现记录.jsonl", "项目表.json"):
                    self.index.pop(name, None)
                if file_key(fd, "账本.jsonl", INDEX_LIMIT, optional=True) != self.index.get("账本.jsonl", (None,))[0]:
                    raise ValueError("索引变更")
                return {}
            perf = self._index(fd, "表现记录.jsonl", performance)
            try:
                deliver = stack.enter_context(child_directory(fd, "交付"))
            except FileNotFoundError:
                self.rounds.clear()
                rows = []
            else:
                rows = self._scan(deliver, ledger)
            threads = self._projects(fd, ledger)
            # 先用精确键取讨论串，再补兼容显示值。真实名为“未归类”的项目仍有自己的键。
            cards = {key: dict(card, 项目=card["项目"] or "未归类",
                               讨论串=threads.get(card["项目"], ""))
                     for key, card in ledger.items()}
            for name in ("账本.jsonl", "表现记录.jsonl"):
                before = self.index.get(name, (None,))[0]
                if file_key(fd, name, INDEX_LIMIT, optional=True) != before:
                    raise ValueError("索引变更")
        return self.api.merge(cards, rows, perf)
