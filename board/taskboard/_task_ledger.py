"""源自框架 bin/frclyo/ledger.py 的 read_events、fold。只处理已核验的账本字节。"""
from datetime import datetime
import json
import re


TASK_ID = re.compile(r"^([A-Z]{2})-(\d{8})-(\d{2,})(?:-([A-Z])([1-9]\d*)?)?$")
TERMINAL = {"完成", "放弃"}
ACTIONS = {"开卡", "卡住", "恢复", "完成", "放弃", "备注"}


class LedgerError(Exception):
    """可以直接展示给使用者的输入或数据错误。"""


def read_events(data):
    """保留逐行校验和末行完整性要求。无路径输入、旁路锁或配置依赖。"""
    data = data.decode("utf-8")
    events = []
    lines = data.split("\n")
    if lines[-1] == "":
        lines.pop()
    for number, line in enumerate(lines, 1):
        try:
            e = json.loads(line)
            if not isinstance(e, dict) or e.get("动作") not in ACTIONS:
                raise ValueError("动作无效")
            if not isinstance(e.get("任务"), str) or not e["任务"].strip():
                raise ValueError("任务号为空")
            datetime.strptime(e["时间"], "%Y-%m-%dT%H:%M:%SZ")
            required = {"开卡": ("标题", "项目", "来源", "派活人", "父任务"),
                        "卡住": ("原因",), "恢复": (), "完成": ("结论", "摘要"),
                        "放弃": ("原因",), "备注": ("内容",)}[e["动作"]]
            if any(not isinstance(e.get(k), str) for k in required):
                raise ValueError("必填字段缺失或不是文字")
            if e["动作"] == "完成" and e["结论"] not in ("通过", "未通过"):
                raise ValueError("结论必须为通过或未通过")
        except (ValueError, TypeError, KeyError):
            raise LedgerError("账本第 %d 行无效" % number) from None
        # 卡片路径从不参与本页计算，也不回查配置。
        e.pop("卡片文件", None)
        events.append(e)
    if data and not data.endswith("\n"):
        raise LedgerError("账本末行没有换行")
    return events


def fold(events):
    """按追加顺序重放；备注不改变状态，恢复回到开卡状态。"""
    cards = {}
    for number, e in enumerate(events, 1):
        task, action = e["任务"], e["动作"]
        if action == "开卡":
            if task in cards:
                raise LedgerError("账本第 %d 行重复开卡" % number)
            cards[task] = dict(e, 状态="开卡", 事件=[], 原因="", 结论="", 摘要="")
        elif task not in cards:
            raise LedgerError("账本第 %d 行任务未开卡" % number)
        c = cards[task]
        if action != "开卡":
            reopening = (action == "恢复" and c["状态"] in TERMINAL and
                         isinstance(e.get("轮次"), str) and
                         re.fullmatch(r"[A-Za-z0-9_-]+", e["轮次"]))
            if c["状态"] in TERMINAL and not reopening:
                raise LedgerError("账本第 %d 行操作了已结束的卡" % number)
            if action == "恢复" and c["状态"] != "卡住" and not reopening:
                raise LedgerError("账本第 %d 行恢复了未卡住的卡" % number)
            if action == "卡住" and c["状态"] == "卡住":
                raise LedgerError("账本第 %d 行重复卡住" % number)
            if action != "备注":
                c["状态"] = "开卡" if action == "恢复" else action
                c["原因"] = e.get("原因", "")
                c["结论"] = e.get("结论", "")
                c["摘要"] = e.get("摘要", "")
        c["事件"].append(e)
        c["更新"] = e["时间"]
    return cards
