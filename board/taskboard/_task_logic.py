"""从框架 board/board.py 提取账本投影、轮次判断、验收周期和状态优先级。

只消费调用方提供的快照和可选探针。沿用只读入口中禁用正文、估时、
费用、额外扫描与对话查询时的行为，不从编号推断项目或用途。
"""
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re

import _task_ledger as ledger


def parse_iso(s):
    """把账本 UTC 时间转成秒数；转不了返回 None。"""
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def panel_number(value):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value
    except OverflowError:
        pass
    return None


def panel_timestamp(value):
    """接受 UTC ISO 8601 的 Z、+00:00 和小数秒；无时区的时间不猜测。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return panel_number(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def read_ledger(data):
    """保留追加顺序用于周期判断，按时间稳定排序用于展示。"""
    cards = {}
    for key, c in ledger.fold(ledger.read_events(data)).items():
        state = {"开卡": "ready", "卡住": "blocked", "完成": "done", "放弃": "dropped"}[c["状态"]]
        cards[key] = {
            "数据源": "账本", "卡号": key, "标题": c["标题"], "项目": c["项目"],
            "派活人": c["派活人"], "派给": "",
            "来源": c["来源"], "父任务": c["父任务"], "卡片文件": c.get("卡片文件"),
            "状态": state, "创建": parse_iso(c["时间"]), "开始": None,
            "完成": parse_iso(c["更新"]) if c["状态"] in ledger.TERMINAL else None,
            "更新": max(parse_iso(e["时间"]) for e in c["事件"]),
            "卡住原因": c["原因"], "结论": c["结论"], "放弃原因": c["原因"] if state == "dropped" else "",
            # 折叠和周期边界按追加顺序判断。展示仍按时间稳定排序，不受时钟回拨影响。
            "_原事件": c["事件"],
            "事件": [{"类型": e["动作"], "时间": parse_iso(e["时间"]), "内容": e}
                     for e in sorted(c["事件"], key=lambda e: e["时间"])],
            "留言": [], "执行记录": ([{"结果": "completed", "摘要": c["摘要"],
                "附加": {"验收": c["结论"]}, "结束": parse_iso(c["更新"])}] if state == "done" else []),
        }
    return cards


def worker_matches(command, task, rnd, worker):
    """只核对入口脚本和位置参数，不能从后面的任务说明文件猜归属。"""
    if worker == "local":
        # 只接受本仓库入口在参数首部的调度形式。无法证明归属时不要把 PID 当成活动。
        if not task or not rnd:
            return None
        entry = str(Path(__file__).absolute().parents[2] / "bin" / "aw")
        prefix = r"^(?:[^ \n]*/)?[Pp]ython[0-9.]*\s+(?:(?:-I|-B|-X\s+utf8|-Xutf8)\s+)*"
        pattern = prefix + re.escape(entry) + r"\s+(?:local\s+run|run\s+local)\s+(\S+)\s+(\S+)(?=\s|$)"
        match = re.match(pattern, command)
        return match.groups() == (task, rnd) if match else None
    match = re.search(r"(?:^|[/\s])([a-zA-Z]+)-worker\.sh(?=\s|$)", command)
    if task is None or not match:
        return bool(match)
    # 截短命令行、其他程序参数里出现的脚本名均不足以证明本轮活跃。
    args = command[match.end():].split()
    entry = re.sub(r"^(?:\S*/)?(?:bash|zsh|sh)\s+", "", command[:match.end()])
    if entry.startswith("-") or len(entry.split()) != 1:
        return None
    if len(args) < 2 or not all(re.fullmatch(r"[A-Za-z0-9_-]+", arg) for arg in args[:2]):
        return None
    return args[:2] == [task, rnd] and (not worker or match[1] == worker)


def load_round(task, rnd, rdir, info, rec, probe):
    """只用两份机器记录。没有明确的起止时间时保持空值。"""
    if info is not None and not isinstance(info, dict):
        raise ValueError("运行信息不是对象")
    if rec is not None and (not isinstance(rec, dict) or not rec):
        raise ValueError("回执不是非空对象")
    info = info or {}
    failures = False
    identity = (("任务编号", task), ("任务号", task), ("任务", task),
                ("轮次编号", rnd), ("轮次", rnd))
    mismatch = any(k in (rec or {}) and rec[k] != expected for k, expected in identity)
    receipt = {} if mismatch else rec or {}
    info_mismatch = any(k in info and info[k] != expected for k, expected in identity)
    if info_mismatch:
        failures = rec is None
        info = {}
    start = panel_timestamp(info.get("开始")) or panel_timestamp(receipt.get("开始"))
    end = panel_timestamp(receipt.get("结束"))
    src = receipt or info
    worker = src.get("工人") or info.get("工人") or ""
    timeout = info.get("超时秒")
    if (type(timeout) not in (int, float) or timeout <= 0
            or (isinstance(timeout, float) and not math.isfinite(timeout))):
        timeout = None

    # 有回执就停止进程核对。缺少探针时保留待核状态。
    alive = None
    if mismatch:
        state = "回执归属待核"
    elif rec:
        s = rec.get("状态") or ""
        state = {"执行完成": "done", "超时": "timeout", "失败": "failed"}.get(s)
        if not state:
            state = "done" if rec.get("退出码") == 0 else "failed"
    elif failures:
        state = "待核实"
    elif info:
        pid = info.get("进程号")
        if type(pid) is not int or pid <= 0:
            failures = True
            state = "待核实"
        else:
            if probe is not None:
                alive = probe(pid, task, rnd, worker)
            state = "interrupted" if alive is False else "running"
    else:
        state = "准备中"

    active = alive is True and rec is None and not failures
    receipt_errors = receipt.get("错误")
    network_interrupted = receipt.get("状态") == "网络中断" or (
        isinstance(receipt_errors, list) and any(
            isinstance(error, str) and error.startswith("网络中断：") for error in receipt_errors))
    # 并行重选另核登记和回执。保留旧格式缺字段的兼容性，明确错配不能拼成一轮。
    # 展示时兜底的 failed 不证明执行结束，布尔值也不能当作整数退出码。
    outcome, code = receipt.get("状态"), receipt.get("退出码")
    # 正式终态或旧回执的独立退出码均可作证。准备失败没有执行区间，矛盾的结果不重选。
    terminal = outcome in ("执行完成", "失败", "超时", "网络中断")
    confirmed = terminal if code is None else (
        type(code) is int and (not terminal or (code == 0) == (outcome == "执行完成")))
    comparable = (not mismatch and not info_mismatch
                  and ("工人" not in info or info["工人"] == worker)
                  and ("工人" not in receipt or receipt["工人"] == worker)
                  and outcome != "准备失败" and confirmed)
    return {
        "任务": task, "轮次": rnd, "目录": rdir, "状态": state,
        "工人": worker, "模型": src.get("模型") or "",
        "档位": src.get("思考档位") or src.get("变体") or info.get("档位") or "",
        "开始": start, "结束": end, "超时秒": timeout,
        "用量": None, "退出码": receipt.get("退出码"),
        "标题": "", "项目": "", "需输入": None, "有结果": False,
        "_待核进程": bool(info) and state == "running" and alive is None,
        "_实录开始": start, "_估时": False,
        "_异常写入": None, "_可比回执": comparable, "_旧回执与运行相符": False,
        "网络中断": network_interrupted,
        "_ev": os.path.join(rdir, "events.jsonl"), "_result": None,
        "_漏读": failures, "_活跃": active, "_记录结束": end,
    }


def round_order(name):
    """正式轮次按数字排序，和日审一致；兼容的旧目录排在正式轮次之前。"""
    return (1, int(name[1:]), name) if re.fullmatch(r"r[0-9]+", name) else (0, 0, name)


def current_round(rows, events):
    """按最后一次恢复划分验收周期，手选历史轮次不改变任务结论。"""
    resumes = [e for e in events if e["动作"] == "恢复"]
    if not resumes:
        return max(rows, key=lambda r: round_order(r["轮次"]), default=None)
    # 重开事件先于建目录。即使轮名逆序或目录尚未落盘，也不借用旧轮的通过记录。
    event = resumes[-1]
    anchor = next((r for r in rows if r["轮次"] == event.get("轮次")), None)
    boundary = parse_iso(event["时间"])
    former = {e.get("轮次") for e in resumes[:-1] if isinstance(e.get("轮次"), str)}
    # 收卡时紧邻完成事件的例外备注记录了当时已占的轮名。按追加顺序截到本次恢复，
    # 即便旧文件重存或收卡与重开同秒，也不能把清单里的旧轮当作新派发。
    for index, note in enumerate(events):
        if note is event:
            break
        names = note.get("轮次清单")
        if (note["动作"] == "备注" and events[index + 1]["动作"] == "完成"
                and note["内容"].startswith("回执例外：") and isinstance(names, list)):
            former.update(name for name in names if isinstance(name, str))
    # 恢复先于准备。并行轮可比重开指定轮更早启动，周期起点只取账本恢复时刻。
    later = []
    for row in rows:
        if row is anchor or row["轮次"] in former:
            continue
        stamp = row.get("_实录开始") or row.get("_记录结束") or row.get("_异常写入")
        if row["状态"] == "准备中":
            stamp = row["开始"]
        # 同秒启动的证据不随进程消失而失效。旧交付仅在同秒结束，不能重提旧请求。
        same_second = stamp == boundary and (
            row["状态"] in ("running", "interrupted", "回执归属待核")
            or row.get("_异常写入") is not None or (row.get("_记录结束") or 0) > boundary
            or row.get("_旧回执与运行相符"))
        if stamp is not None and (stamp > boundary or same_second):
            later.append(row)
    # 同周期数字轮仍按编号比较，时钟回拨也不能让 r9 覆盖明确重开的 r10。
    if anchor and re.fullmatch(r"r[0-9]+", anchor["轮次"]):
        later.append(anchor)
    return max(later, key=lambda r: round_order(r["轮次"]), default=anchor)


def _closure_round(card, events, rows):
    """只在本周期的实录中定位末次完成事件。轮号、目录顺序和表现记录不能代替回执。"""
    if not card or card.get("数据源") != "账本" or card["状态"] != "done" or len(events) < 2:
        return None
    close, previous = events[-1], events[-2]
    if (close["动作"] != "完成" or close.get("结论") != card["结论"]
            or (previous["动作"] == "备注" and previous["内容"].startswith("回执例外："))):
        return None
    finished = parse_iso(close["时间"])
    if not finished or finished != card["完成"]:
        return None

    # 以追加顺序定位周期。已被旧周期占用的名字不能因重存回执而重新归属。
    cycle = next((i for i in range(len(events) - 2, 0, -1) if events[i]["动作"] == "恢复"), 0)
    opening = events[cycle]
    boundary = parse_iso(opening["时间"])
    if events[0]["动作"] != "开卡" or not boundary or boundary > finished:
        return None
    former = set()
    for i in range(cycle):
        event = events[i]
        if event["动作"] in ("开卡", "恢复", "完成", "放弃"):
            if parse_iso(event["时间"]) > boundary:
                return None
            if isinstance(event.get("轮次"), str):
                former.add(event["轮次"])
        if (event["动作"] == "备注" and events[i + 1]["动作"] == "完成"
                and event["内容"].startswith("回执例外：") and isinstance(event.get("轮次清单"), list)):
            former.update(n for n in event["轮次清单"] if isinstance(n, str))

    # 显式字段即使为空或错配也不能降级为旧格式。旧格式只采纳唯一有效执行区间。
    match = None
    for row in rows:
        name = row["轮次"]
        if name in former or ("轮次" in close and close["轮次"] != name):
            continue
        # 读取层已核验的投影与直接调用 Candidate.round 的原始行分别有自己的回执标记。
        if (row.get("_回执", row.get("_可比回执")) is not True or row.get("_未确证")
                or row.get("_漏读") or row["状态"] not in ("done", "failed", "timeout")):
            continue
        start, end = panel_number(row.get("_实录开始")), panel_number(row.get("_记录结束"))
        if not start or not end or not boundary <= start <= end <= finished:
            continue
        if cycle and end == boundary and name != opening.get("轮次"):
            continue
        if match is not None:
            return None
        match = row
    return match


def build_tasks(cards, rounds, perf):
    """按账本和本次扫描合并，永不在来源缓存上写入验收或弹出事件。"""
    tasks = {}
    for row in rounds:
        r = dict(row)
        t = tasks.setdefault(r["任务"], {"任务": r["任务"], "轮次": [], "看板": None})
        r["验收"] = None
        p = perf.get((r["任务"], r["轮次"]))
        if p is not None:
            if p.get("通过验收") is True:
                r["验收"] = "通过"
            elif p.get("通过验收") is False:
                r["验收"] = "未通过"
        t["轮次"].append(r)

    for key, card in cards.items():
        t = tasks.setdefault(key, {"任务": key, "轮次": [], "看板": None})
        t["看板"] = dict(card)

    for t in tasks.values():
        t["轮次"].sort(key=lambda r: round_order(r["轮次"]))
        c = t["看板"]
        # 只供本次聚合的原事件不进入详情；展示顺序与当前验收对象相互独立。
        events = t["_事件"] = c.pop("_原事件", []) if c else []
        closed = t["_结案轮"] = _closure_round(c, events, t["轮次"])
        if closed is not None:
            # 只覆盖有归属的本轮验收，列表与详情共用这条本次合并的行。
            closed["验收"] = c["结论"]
            t["_当前"] = closed
        else:
            t["_当前"] = current_round(t["轮次"], events)
        t["标题"] = (c and c["标题"]) or next((r["标题"] for r in reversed(t["轮次"]) if r["标题"]), "") or t["任务"]
        t["项目"] = (c and c["项目"]) or ""
        t["负责对话"] = "未登记"
        t["接手提示"] = ""
        times = [c["完成"], c["创建"], c.get("更新")] if c else []
        times.extend(r["结束"] or r["开始"] for r in t["轮次"])
        t["最近活动"] = max((stamp for stamp in times if stamp), default=0)
    return tasks


VERDICT_TEXT = {"timeout": "超时", "failed": "失败", "interrupted": "中断"}


def task_status(t):
    """终态及明确卡住优先。并行活性逐轮展示，不覆盖当前轮交付。"""
    c, last = t["看板"], t.get("_当前", t["轮次"][-1] if t["轮次"] else None)
    if not c or c.get("数据源") != "账本":
        if last and last["状态"] == "running":
            return "进行中", "run"
        label = "未登记"
        suffix = VERDICT_TEXT.get(last["状态"]) if last else None
        return label + ("（%s）" % suffix if suffix else ""), "gray"
    # 人工账本决定任务层状态；旧轮次的失败/需输入不能推翻最终验收或放弃。
    if c["状态"] == "dropped":
        return "已放弃", "gray"
    if c["状态"] == "done":
        return c["结论"], "ok" if c["结论"] == "通过" else "bad"
    if c["状态"] == "blocked":
        return "卡住", "bad"
    if not last or last["状态"] == "准备中":
        return "准备中", "wait"
    if last["状态"] in ("回执归属待核", "待核实"):
        return last["状态"], "wait"
    if last["状态"] == "running":
        return ("待核实", "wait") if last.get("_待核进程") else ("进行中", "run")
    if last["验收"]:
        return last["验收"], "ok" if last["验收"] == "通过" else "bad"
    if last.get("网络中断"):
        return "网络中断", "bad"
    if last["状态"] == "interrupted":
        return "中断", "bad"
    if last["需输入"]:
        return "等输入", "wait"
    if last["状态"] in VERDICT_TEXT:
        return VERDICT_TEXT[last["状态"]], "bad"
    if last.get("_自报失败"):
        return "工人自报失败，待复核", "bad"
    return "待验收", "wait"
