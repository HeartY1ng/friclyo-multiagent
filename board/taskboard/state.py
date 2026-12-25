"""按本次核对结果展示全部活跃工人。仅选中任务加载历史与可展开摘要。"""
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime
from hashlib import blake2s
import re
import secrets
import time

import adapter
from records import Records, model_fields, output_names, valid_id

# 同一预览进程的所有快照共用。只向页面传递摘要，不保存轮名对照表。
_ROUND_SALT = secrets.token_bytes(32)


def local(stamp):
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if adapter._stamp(stamp) else ""


def verdict(api, task):
    """先沿用候选账本优先级，再将不确定和明确终态映射到扩展状态。"""
    code, _ = api.board.task_status(task)
    card = task["看板"] or {}
    current = task["_当前"] or {}
    if card.get("状态") == "done":
        if code == "未通过":
            return "已结案未通过", "账本已结案，验收未通过", ""
        if code == "通过":
            return adapter._STATUS[code]
        return "待核实", "结案记录缺少明确验收结论", "核对验收记录"
    if code == "已放弃":
        return "已终止", "账本已记录放弃", ""
    if code == "卡住":
        return adapter._STATUS["等输入" if card.get("等输入") else "卡住"]
    if code == "中断":
        return "失联", "工人已中断，未收到回执", "核对运行和交付记录"
    if code == "回执归属待核":
        return "待核实", "回执与本轮不符", "核对任务号和轮次"
    if current.get("_未确证") or (code == "进行中" and not current.get("_活跃")):
        note = "已有运行登记，尚无回执" if current.get("状态") == "running" else "运行记录待核实"
        return "待核实", note, "核对工人和交付记录"
    if code == "进行中":
        return "进行中", "暂无活动记录", ""
    if code == "通过":
        return "待核实", "本轮验收通过，任务尚未结案", "核对账本结案记录"
    if code == "未通过" and card.get("状态") == "ready":
        return "受阻", "本轮验收未通过，任务尚未结案", "核对未通过项和后续安排"
    if code == "待验收":
        return "待验收", "已收到执行完成回执，等待验收", "核对交付并记录验收结论"
    if code == "准备中" and not current:
        return "待派", "已登记，未见本周期的运行记录", "核对派发进度"
    if code == "待核实":
        return "待核实", "任务状态待核实", "核对账本与运行记录"
    return adapter._STATUS.get(code, ("待核实", "任务状态待核实", "核对任务记录"))


def active(row):
    return row.get("_活跃") and row["状态"] == "running" and not row.get("_漏读")


def worker_count(tasks):
    total = 0
    for task in tasks.values():
        if task["看板"]["状态"] != "ready":
            continue
        for row in task["轮次"]:
            if active(row):
                total += 1
            elif row.get("_核对未知") and (row is task["_当前"] or row.get("_待核进程")):
                # 只有本次核对确实没有结论或当前轮缺有效进程号才影响计数。
                return None
    return total


def recorded(row):
    return max(adapter._stamp(row["_实录开始"]), adapter._stamp(row["_记录结束"]))


def evidence_time(task):
    card = task["看板"]
    return max([adapter._stamp(card.get("更新")), adapter._stamp(card.get("完成"))]
               + [recorded(row) for row in task["轮次"]])


def has_content(task):
    return (task["看板"]["状态"] in ("done", "blocked", "dropped")
            or any(r["状态"] != "准备中" or r.get("验收") for r in task["轮次"]))


def visible_round(row):
    status = row["状态"]
    if status == "running" and not active(row):
        status = "待核实"
    if row.get("网络中断") and status == "failed":
        return "网络中断"
    if status == "done":
        return "已收到执行完成回执"
    if status == "running":
        return "执行中"
    return adapter._EXECUTION.get(status, "运行情况待核实")


def round_meta(row, index, waiting=False):
    name = row["轮次"]
    rid = name if re.fullmatch(r"r[0-9]{1,10}", name) else ""
    key = ""
    if not rid:
        identity = (row["任务"] + "\0" + name).encode("utf-8")
        key = blake2s(identity, key=_ROUND_SALT, digest_size=12).hexdigest()
    label = rid or "命名轮次 %d" % index
    review = row.get("验收")
    summary = visible_round(row)
    if waiting and row["状态"] == "done" and not review:
        summary += "，尚待验收"
    meta = {"label": label, "rid": rid, "roundKey": key, "time": local(recorded(row)), "summary": summary,
            "verdict": "验收结论为" + review if review in ("通过", "未通过") else "",
            "events": [], "files": [], **row["_模型"]}
    if row.get("_用量") is not None:
        meta["usage"] = row["_用量"].copy()
    return meta


def direct_execution(task):
    current = task["_当前"]
    return bool(current and current.get("_有登记"))


def task_model(task, children):
    if direct_execution(task):
        return task["_当前"]["_模型"]
    if children:
        return model_fields(note="统筹 · 未直接执行")
    if task["_当前"] and task["_当前"]["状态"] != "准备中":
        return task["_当前"]["_模型"]
    if task["看板"]["状态"] == "ready":
        return model_fields(note="未派发")
    return model_fields()


def brief(task, status, children):
    card = task["看板"]
    current = task["_当前"] or {}
    ident = task["任务"]
    state, action, follow = status
    if state in ("已完成", "已结案未通过") and card.get("验收摘要"):
        action += " · " + card["验收摘要"]
    elif current.get("_操作") and state in ("受阻", "待验收", "已完成", "已结案未通过") and card["状态"] != "blocked":
        action += " · " + current["_操作"]
    if len(task["轮次"]) > 1 and current and card["状态"] == "ready" and not active(current):
        name = current["轮次"]
        if re.fullmatch(r"r[0-9]{1,10}", name):
            action = name + " · " + action
    fields = task_model(task, children)
    owner = fields["worker"]
    if not owner and children and not direct_execution(task) and card["讨论串"]:
        owner = card["项目"] + "项目组"
    rounds = [round_meta(row, i, row is current and state == "待验收")
              for i, row in enumerate(task["轮次"], 1)]
    return {
        "id": ident, "title": card["标题"], "goal": card["目标"], "project": card["项目"],
        "projectKind": card.get("项目类型", "named" if card["项目"] else "missing"),
        "parent": card["父任务"], "thread": card["讨论串"], "owner": owner, "demo": False,
        "state": state, "action": action, "next": follow, "actionAt": "",
        "updated": local(evidence_time(task)), "loaded": False, "rounds": rounds, **fields,
    }


def summarize_children(tasks, children, views):
    """只沿真实父子边自下而上汇总，避免把孙任务重复计数或把父任务算成工人。"""
    left = {key: len(children[key]) for key in views}
    queue = deque(key for key in views if not left[key])
    seen = 0
    while queue:
        key = queue.popleft()
        seen += 1
        view = views[key]
        if children[key]:
            counts = Counter(views[child]["state"] for child in children[key])
            parts = ["%d 项%s" % (n, state) for state, n in sorted(counts.items())]
            summary = "共 %d 项子任务，" % len(children[key]) + "，".join(parts)
            if not direct_execution(tasks[key]) and tasks[key]["看板"]["状态"] == "ready":
                if counts["进行中"]:
                    view["state"] = "进行中"
                    summary = "子任务正在推进 · " + summary
                if view["state"] == "待核实":
                    summary += " · 本任务记录待核实"
                view["action"] = summary
                view["next"] = "核对子任务的交付和验收记录"
            else:
                view["action"] += " · " + summary
        parent = view["parent"]
        if parent:
            left[parent] -= 1
            if not left[parent]:
                queue.append(parent)
            if view["goal"] == view["title"]:
                view["goal"] += " · 所属任务「%s」" % views[parent]["title"]
    if seen != len(views):
        raise ValueError("账本父子关系成环")


def historical_closures(task, view, parse_iso):
    """只投影已重开的完成事件。按追加顺序划周期，绝不改候选的当前轮或验收。"""
    events = task["_事件"]
    if not any(e["动作"] == "完成" for e in events[:-1]):
        return
    starts, anchors, closures = [], {}, []
    ordered = True
    for i, event in enumerate(events):
        action = event["动作"]
        if action in ("开卡", "恢复"):
            stamp = adapter._stamp(parse_iso(event["时间"]))
            if not stamp or (starts and stamp <= starts[-1]):
                ordered = False
            name = event.get("轮次")
            if action == "恢复" and isinstance(name, str) and name:
                if name in anchors:
                    ordered = False
                anchors[name] = len(starts)
            starts.append(stamp)
        elif (action == "完成" and i + 1 < len(events) and events[i + 1]["动作"] == "恢复"
              and event.get("结论") in ("通过", "未通过")):
            finished = adapter._stamp(parse_iso(event["时间"]))
            exception = events[i - 1]["内容"] == "回执例外："
            closures.append((len(starts) - 1, finished, event, exception))

    # 只看已有轻量元数据。缺起点又没有恢复锚点时，不能排除同周期还有别的轮次。
    groups = defaultdict(list)
    if ordered:
        for row, out in zip(task["轮次"], view["rounds"]):
            name = row["轮次"]
            start = adapter._stamp(row["_实录开始"])
            if not start and name not in anchors:
                ordered = False
                break
            cycle = bisect_right(starts, start) - 1 if start else anchors[name]
            if (cycle < 0 or anchors.get(name, cycle) != cycle
                    or (cycle and start == starts[cycle] and name not in anchors
                        and adapter._stamp(row["_记录结束"]) <= start)):
                ordered = False
                break
            groups[cycle].append((row, out))

    facts = []
    for cycle, finished, event, exception in reversed(closures):
        decision = event["结论"]
        at = local(finished)
        verdict_text = "验收结论为" + decision
        if (ordered and not exception and starts[cycle] <= finished <= starts[cycle + 1]
                and len(groups[cycle]) == 1):
            row, out = groups[cycle][0]
            anchor = anchors.get(row["轮次"])
            if (row is not task["_当前"] and row["_回执"] and (cycle == 0 or anchor == cycle)
                    and event.get("轮次", row["轮次"]) == row["轮次"]
                    and 0 < adapter._stamp(row["_实录开始"]) <= adapter._stamp(row["_记录结束"]) <= finished
                    and row.get("验收") in (None, decision)):
                # 只标记本次合并的轮次副本，原验收及缓存保持独立。
                row["_历史结案"] = at
                out["verdict"] = verdict_text
                out["summary"] += " · " + at + " 账本历史结案"
                continue
        # 任务说明可独立于执行轮展示，空任务也不必虚构轮次或改动当前动作。
        facts.append("【账本历史结案 · 轮次未确定】" + (at or "时间未知") + " · " + verdict_text)
    if facts:
        view["goal"] = "\n".join(filter(None, [view["goal"], *facts]))


def activity_summary(records, row, now, deadline, live):
    """只用候选摘要出口。二次校验动作、阶段及时间，不保留工具对象、路径或原文。"""
    activity = records.api.activity
    if (row["_漏读"] or row.get("_未确证") or time.monotonic() >= deadline
            or not activity.formal(row["任务"], row["轮次"], row["工人"])
            or (live and (not active(row) or row["需输入"]))
            or (not live and row["状态"] not in ("done", "failed", "timeout", "interrupted"))):
        return "", 0, None
    summary = activity.describe(row, records.deliver, now, deadline, live=live)
    label = adapter.activity_label(summary.get("最近一步"))
    phase = summary.get("阶段")
    stamp = adapter._stamp(summary.get("最近一步时间"))
    start, end = row["_实录开始"], row["_记录结束"]
    steps = summary.get("步数")
    if type(steps) is not int or not 0 < steps < 10**9:
        steps = None
    if (not label or phase not in ("进行中", "完成", "失败", "历史")
            or (stamp and (stamp > now or (start and stamp < start) or (end and stamp > end)))):
        return "", 0, steps
    # 缺少时间依据的动作只能当历史。
    if not live or not stamp or phase == "历史" or now - stamp >= activity.FRESH:
        prefix = "上次活动 · "
    elif phase == "进行中":
        prefix = "正在"
    else:
        prefix = "刚"
    return prefix + label, stamp, steps


def live_rows(records, task, view, now, deadline):
    """每个已核实的活跃轮次都补一条轻量摘要。同任务并行时也保留各自动作和时间。"""
    if task["看板"]["状态"] != "ready":
        return False
    actions = []
    latest = 0
    for row, out in zip(task["轮次"], view["rounds"]):
        if not active(row):
            continue
        verb, stamp, _ = activity_summary(records, row, now, deadline, True)
        records.verify_pending(row)
        latest = max(latest, stamp)
        at = local(stamp)
        text = verb or "暂无活动记录"
        out["summary"] = "执行中 · " + " ".join(filter(None, [at, text]))
        current = row is task["_当前"]
        actions.append((current, out["label"], out["worker"], at, text))
    if not actions:
        return False
    # 比较原始时间戳，再显示本机分钟。当前轮仍由账本和运行记录决定。
    view["actionAt"] = local(latest)
    if len(actions) == 1 and actions[0][0]:
        view["action"] = actions[0][-1]
    else:
        entries = [" ".join(filter(None, fields)) for _, *fields in actions]
        if not active(task["_当前"] or {}):
            entries.insert(0, view["action"])
        view["action"] = " · ".join(entries)
    return True


def details(records, task, view, now, deadline):
    """历史动作只进选中任务各轮的过程和摘要，任务级动作由全表的轻量流程产生。"""
    card = task["看板"]
    view["loaded"] = True
    for row, out in zip(task["轮次"], view["rounds"]):
        events = out["events"]
        start, end = row["_实录开始"], row["_记录结束"]
        if local(start):
            events.append(local(start) + " 开始执行")
        if active(row):
            events.append(out["summary"])
        else:
            verb, stamp, steps = activity_summary(records, row, now, deadline, False)
            if verb:
                events.append(" ".join(filter(None, [local(stamp), verb])))
            if steps:
                events.append("活动摘要记录 %d 步操作" % steps)
        if row.get("_操作"):
            events.append(row["_操作"])
        if local(end):
            events.append(local(end) + " 记录执行结束")
        if local(start) and local(end) and end >= start:
            events.append("实录用时 %d 秒" % int(end - start))
        if row.get("_有结果"):
            events.append("回执已登记结果校验值")
        # 只有旧接口缺少该键时才回退。明确的 None 表示轮次归属未确定。
        closed = row is task.get("_结案轮", task["_当前"]) and card["状态"] == "done"
        if closed:
            if card.get("验收摘要"):
                events.append("账本摘要 · " + card["验收摘要"])
            if local(card["完成"]):
                events.append(local(card["完成"]) + " 账本结案")
        review = "暂无本轮验收记录"
        if row.get("_历史结案"):
            events.append(row["_历史结案"] + " 账本历史结案 · " + out["verdict"])
            review = ""
        elif out["verdict"]:
            review = ("账本结案 · " if closed else "轮次验收记录 · ") + out["verdict"]
        if row["_回执"] or out["verdict"]:
            # 历史结案时间和来源已随结论列入事件，正文无需在回执行重复。
            summary = visible_round(row) if row.get("_历史结案") else out["summary"]
            evidence = [("回执 · " if row["_回执"] else "") + summary]
            if out["worker"]:
                evidence.append("执行者 " + out["worker"])
            evidence.extend(events)
            if review:
                evidence.append(review)
            out["files"].append({"name": "回执与验收摘要" if row["_回执"] else "验收摘要",
                                 "body": "。".join(evidence) + "。"})
            for name in output_names(records.deliver, row):
                out["files"].append({"name": name, "body": "本轮交付目录中已核实的非空文件。仅列名称，未读取内容。"})


class State:
    def __init__(self, framework, *, fixture_root=None):
        self.records = Records(framework, fixture_root=fixture_root)

    def __call__(self, requested=""):
        tasks = self.records.tasks()
        now = time.time()
        children = defaultdict(list)
        for key, item in tasks.items():
            if not valid_id(key) or item["任务"] != key or not item["看板"]:
                raise ValueError("任务归属不符")
            if item["看板"]["父任务"]:
                children[item["看板"]["父任务"]].append(key)
            # _当前 是原候选按恢复周期选定的对象，与页面时间顺序相互独立。
            item["轮次"].sort(key=lambda row: (recorded(row), self.records.api.board.round_order(row["轮次"])),
                            reverse=True)
        order = sorted(tasks, key=lambda key: (-evidence_time(tasks[key]), key))
        views = {key: brief(tasks[key], verdict(self.records.api, tasks[key]), children[key]) for key in order}
        summarize_children(tasks, children, views)
        for key in order:
            historical_closures(tasks[key], views[key], self.records.api.board.parse_iso)
        with self.records.api.activity.history_budget():
            deadline = time.monotonic() + 0.5
            running = [key for key in order if live_rows(self.records, tasks[key], views[key], now, deadline)]
            if requested in views:
                selected = requested
            elif running:
                selected = running[0]
            else:
                selected = next((key for key in order if has_content(tasks[key])), order[0] if order else "")
            if selected:
                details(self.records, tasks[selected], views[selected], now, deadline)
        return {"at": local(now), "selected": selected, "tasks": list(views.values()),
                "workers": worker_count(tasks)}
