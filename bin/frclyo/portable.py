"""Windows 原生入口。共用数据格式；macOS 专属权限和进程控制不做空实现。"""
from pathlib import Path
import sys

from . import config

HELP = """friclyo-multiagent · Windows · Python 3.11+
aw.cmd init                     初始化本机数据目录，不改 PATH
aw.cmd doctor                   检查数据目录和 Python，不发网络请求
aw.cmd local doctor             只读检查 Ollama、LM Studio、llama.cpp
aw.cmd local models|ask|run -h  选择本地模型，问答或按任务卡执行
aw.cmd ledger -h                账本、开卡与验收
aw.cmd card new -h              新建任务卡
aw.cmd changelog -h             记录改动与撤销方法
aw.cmd dispatch queue.json      本机文本任务队列，顺序执行，支持 --dry-run
aw.cmd handoff [任务号] --json  只读交接
aw.cmd board [--port 8789]      前台只读看板，Ctrl+C 退出
参见 docs/windows-local.md。外部 CLI 的 macOS 沙箱不会在此平台启动。
"""


def route(command, args):
    # 返回 None 只允许向下进入明确列出的、跨平台共用的处理器。
    if command in ('ledger', 'card', 'handoff', 'changelog', 'local', 'dispatch'):
        return None
    if command == 'run' and args[:1] == ['local']:
        return None
    if command in ('init', '初始化', 'doctor') and not args:
        cfg = config.load() if command == 'doctor' else config.ensure_layout()
        print('Python', sys.version.split()[0], '·', cfg['work_dir'])
        print('数据目录已准备' if command != 'doctor' else '路径配置有效，运行 aw.cmd local doctor 检查模型。')
        return 0
    if command == 'board':
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'board/taskboard'))
        try:
            import preview
            return preview.board_main(args)
        finally:
            sys.path.pop(0)
    print('Windows 原生模式不支持此命令或参数，请运行 aw.cmd help。', file=sys.stderr)
    return 2
