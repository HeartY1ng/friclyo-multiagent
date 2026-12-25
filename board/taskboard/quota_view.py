"""正式看板与显式预览共用的额度白名单。只处理内存数据。"""
from datetime import datetime
import time

PROVIDERS = {"deepseek": "DeepSeek", "moonshotai-cn": "Kimi", "xiaomi": "MiMo",
             "zai-coding-plan": "GLM 编程套餐", "zhipuai": "GLM 智谱按量付费"}
GROUPS = ("Gemini Models", "Claude and GPT models")
WINDOWS = {"Weekly Limit Remaining": "本周", "Five Hour Limit Remaining": "5 小时"}
MAX_NUMBER = 2**53 - 1
MAX_AGE = 180  # 正式缓存正常每分钟更新一次。


def _number(value):
    if type(value) in (int, float) and -MAX_NUMBER <= value <= MAX_NUMBER:
        return value


def _select(value, allowed):
    if type(value) is str and len(value) <= 64 and value in allowed:
        return value
    return ""


def _items(value):
    if type(value) is not list:
        return []
    return [v for v in value[:32] if type(v) is dict]


def snapshot(health):
    """有界摘取标量，不保留任何原始容器、错误正文、说明或自定义名称。"""
    if type(health) is not dict:
        return []
    result = []
    now = time.time()

    def take(provider, parent, window):
        missing = window.get("本次未返回", False) is not False
        stamp = _number(window.get("更新时间", None if missing else parent.get("更新时间")))
        if stamp is None or not 0 < stamp <= now:
            stamp = None
        reset = _number(window.get("重置"))
        failed = missing or "错误" in parent or "错误" in window
        if "查询时间" in parent:
            checked = _number(parent["查询时间"])
            if checked is None or not 0 < checked <= now:
                failed = True
        row = dict(provider=provider, stamp=stamp, reset=reset,
                   stale=failed or (window.get("重置") is not None and reset is None))
        if provider == "Codex":
            row.update(minutes=_number(window.get("窗口分钟")), used=_number(window.get("已用")))
        elif provider == "agy":
            group = _select(window.get("模型组"), GROUPS)
            label = WINDOWS.get(_select(window.get("名字"), WINDOWS))
            if window and not (group and label):
                return
            row.update(group=group, label=label, left=_number(window.get("剩余")))
        elif provider == PROVIDERS["zai-coding-plan"]:
            row.update(label=_select(window.get("名字"), ("编程额度", "MCP 月度")),
                       unit=_select(window.get("单位"), ("%", "次")),
                       used=_number(window.get("已用")), limit=_number(window.get("限额")))
        else:
            row.update(currency=_select(parent.get("币种"), ("CNY", "USD")),
                       balance=_number(parent.get("余额")))
        result.append(row)

    for key, provider in (("codex", "Codex"), ("agy", "agy")):
        parent = health.get(key)
        if type(parent) is dict and parent:
            # 旧 Codex 只有 primary 摘要。有窗口列表时不重复加入摘要。
            fallback = parent if key == "codex" and "窗口" not in parent else {}
            for window in _items(parent.get("窗口")) or [fallback]:
                take(provider, parent, window)
    for parent in _items(health.get("余额")):
        key = _select(parent.get("provider"), PROVIDERS)
        if key:
            windows = _items(parent.get("额度")) if key == "zai-coding-plan" else []
            for window in windows or [{}]:
                take(PROVIDERS[key], parent, window)
    return result


def _local(stamp):
    if stamp is not None and 0 < stamp < 253402300800:
        try:
            return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OverflowError, OSError):
            pass
    return ""


def _duration(minutes):
    if minutes is None or not 0 < minutes <= 525600 or int(minutes) != minutes:
        return "额度"
    if minutes == 10080:
        return "本周"
    return "%d 小时" % (minutes // 60) if minutes % 60 == 0 else "%d 分钟" % minutes


def rows(snapshot, *, offline=False):
    """每次展示重新判断年龄和重置时间，失败查询不能刷新成功时间。"""
    now = time.time()
    result = []
    for item in snapshot:
        provider = item["provider"]
        stamp, reset = item["stamp"], item["reset"]
        at = _local(stamp) if stamp is not None and stamp <= now else ""
        reset_at = _local(reset)
        stale = (offline or item["stale"] or not at or now - stamp >= MAX_AGE
                 or (reset is not None and (not reset_at or reset <= now)))
        label = item.get("label") or "额度"
        if provider == "Codex":
            label = _duration(item["minutes"])
        elif "balance" in item:
            label = "余额"
        row = dict(provider=provider, group=item.get("group", ""), label=label, kind="unknown",
                   remaining=None, used=None, limit=None, unit="", asOf=at, resetAt=reset_at, stale=True)
        result.append(row)
        if not at:
            continue
        used, limit = item.get("used"), item.get("limit")
        if "balance" in item:
            if item["balance"] is not None and item["currency"]:
                row.update(kind="balance", remaining=item["balance"], unit=item["currency"], stale=stale)
        elif item.get("unit") == "次":
            if (item["label"] == "MCP 月度" and used is not None and limit is not None
                    and limit > 0 and 0 <= used <= limit and int(used) == used and int(limit) == limit):
                used, limit = int(used), int(limit)
                row.update(kind="count", remaining=limit - used, used=used, limit=limit, unit="次", stale=stale)
        else:
            left = item.get("left")
            if provider == "Codex" or (item.get("label") and item.get("unit") == "%" and limit == 100):
                if used is not None and 0 <= used <= 100:
                    left = 100 - used
            if left is not None and 0 <= left <= 100:
                row.update(kind="percent", remaining=left, unit="%", stale=stale or label == "额度")
    return result
