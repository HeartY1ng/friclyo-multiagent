"""状态页和活动摘要共用的显示规则。"""
import re


def _stamp(value):
    # 时间缺失、占位零、毫秒量级越界值和布尔值都不能补成快照时刻。
    if type(value) in (int, float) and 0 < value < 253402300799:
        return value
    return 0


# 仅映射账本任务可能出现的状态，终态和未核实记录由 state.verdict 核对。
_STATUS = {
    "准备中": ("待派", "尚在准备，未确认开始执行", "核对派发进度"),
    "等输入": ("待决定", "等待补充输入", "确认所需输入"),
    "通过": ("已完成", "验收结论为通过", ""),
    "卡住": ("受阻", "任务卡住", "核对阻塞原因"),
    "超时": ("受阻", "执行超时", "核对执行记录"),
    "失败": ("受阻", "执行失败", "核对交付记录"),
    "网络中断": ("受阻", "网络中断", "核对连接和交付记录"),
    "工人自报失败，待复核": ("受阻", "工人自报失败，待复核", "核对交付记录"),
}


# 只识别活动摘要的固定动词，文件操作归一为类别，任何外带参数都不会被带入结果。
_STEP = re.compile(
    r"(?:上次活动 · |正在|刚)?(运行命令|修改文件|写入文件|读取文件|尝试修改文件|"
    r"搜索代码|查找文件|查看目录|运行测试|检查代码|检查浏览器|请求网页|检查改动|"
    r"检查文件|查网页资料|更新待办|调用工具|读完文件|(?:修改|读取|读完) [A-Za-z_]+\.[A-Za-z]+)"
    r"(（失败）|（未通过）)?"
)


def activity_label(step):
    match = _STEP.fullmatch(step) if type(step) is str else None
    if not match:
        return ""
    verb, result = match.groups()
    if " " in verb:
        verb = "修改文件" if verb.startswith("修改") else "读取文件"
    if verb == "读完文件":
        verb = "读取文件"
    return verb + (result or "")


_EXECUTION = {
    "failed": "执行失败", "timeout": "执行超时", "interrupted": "执行中断",
    "准备中": "准备中", "回执归属待核": "回执归属待核", "待核实": "运行情况待核实",
}
