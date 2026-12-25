"""本机文本工人。只发显式选定的 UTF-8 任务卡，不提供 shell、文件或工具给模型。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from . import config, execution, ledger
from .local_api import LocalAPI, LocalError, _name, _cloud

# 仅用于只读探测。推理时只用显式配置的一个端口，绝不跨服务重试。
SERVERS = {"ollama": 11434, "lmstudio": 1234, "llama.cpp": 8080}
RULE = "仅完成下列文本任务，直接返回答案。你不能运行命令、使用工具或读取文件。"
CARD_LIMIT = 512 * 1024


def _url(server):
    return 'http://127.0.0.1:%d/v1' % SERVERS[server]


def options(cfg, args):
    # 密钥只接受单独环境变量，并绑定同一环境所指的回环地址。自动探测绝不带密钥。
    local = cfg.get('local', {})
    if not isinstance(local, dict) or set(local) - {'base_url', 'model', 'timeout', 'max_tokens'}:
        raise LocalError('local 仅允许 base_url、model、timeout 和 max_tokens。')
    env = os.environ
    env_url = env.get('FRCLYO_LOCAL_URL')
    url = _url(args.server) if args.server else args.url
    if url is None:
        url = env.get('FRCLYO_LOCAL_URL', local.get('base_url', _url('ollama')))
    key = env.get('FRCLYO_LOCAL_API_KEY') if env_url and env_url == url else None
    timeout = local.get('timeout', 120) if args.timeout is None else args.timeout
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise LocalError('超时需为 1 到 600 之间的整数秒。')
    maximum = local.get('max_tokens', 2048) if args.max_tokens is None else args.max_tokens
    if type(maximum) is not int or not 1 <= maximum <= 131072:
        raise LocalError('输出上限需为 1 到 131072 的整数。')
    model = args.model if args.model is not None else env.get('FRCLYO_LOCAL_MODEL', local.get('model'))
    if args.action in ('ask', 'run') or getattr(args, 'live', False):
        if not _name(model) or _cloud(model):
            raise LocalError('请从 local models 选择本地模型，用 --model 指定完整名称。')
    return LocalAPI(url, timeout, key), model, maximum


def _printable(value):
    # 响应是数据，终端输出滤掉控制字符，原文结果文件与校验码保持一致。
    return ''.join(c for c in value if c.isprintable() or c in '\n\t')


def doctor(cfg, args):
    """探测成功只代表能读列表；除非明确 --live，不加载模型或发送文本。"""
    client, model, _ = options(cfg, args)
    # 仅指定模型、超时或输出上限时仍可发现三种服务。试答只发往选定的单一端点。
    local = cfg.get('local', {})
    selected = (args.url is not None or args.server or 'FRCLYO_LOCAL_URL' in os.environ
                or 'base_url' in local or args.live)
    probe_timeout = args.timeout if args.timeout is not None else local.get('timeout', 2)
    cli = r'.\aw.cmd' if os.name == 'nt' else './bin/aw'
    found, ready = False, False
    for name in (['指定服务'] if selected else SERVERS):
        # 常见端口可能是别的应用，拒绝一切非模型列表响应，不探测其它端口。
        api = client if selected else LocalAPI(_url(name), timeout=probe_timeout)
        label = name if selected else '%s (%d)' % (name, SERVERS[name])
        try:
            names = api.models()
        except LocalError as exc:
            print(label, '·', exc)
            continue
        found = True
        print(label, '· 可连接 · %d 个模型' % len(names))
        for item in names[:12]:
            print('  ', item)
        if not names:
            print('  当前没有可选本地模型，请先在模型软件中准备权重。')
            continue
        if model and model not in names:
            print('  指定的模型未列出，请核对模型名称和服务端口。')
            continue
        ready = True
        if args.live:
            api.chat(model, '只回复 OK。', max_tokens=512)
            print('试答成功，已收到非空文本。')
        else:
            which = '' if selected and not args.server else ' --server ' + (args.server or name)
            if args.url:
                which = ' --url ' + args.url
            print('  试答命令示例（替换 MODEL） %s local doctor%s --live --model "MODEL"' % (cli, which))
    if not found:
        print('未找到可用接口。请启动已有的模型服务，或用 --url 指定本机接口。')
    if not args.live:
        print('仅检查模型列表，未试答或下载。配置说明见 docs/windows-local.md。')
    return 0 if ready else 1


def task_text(card):
    try:
        path = config.check_local_path(config._path(os.fspath(card), '卡'))
        raw = execution.safe_read(path, CARD_LIMIT)
        text = raw.decode('utf-8-sig')
    except (UnicodeError, ValueError, OSError, RuntimeError):
        raise LocalError('任务卡应为可读的 UTF-8 普通文件，最大 512 KiB，不能使用链接。') from None
    if not text.strip() or '\x00' in text:
        raise LocalError('任务卡不能为空或含有空字符。')
    return text


def run(cfg, args, api, model, maximum):
    # 用户选择的卡可以在仓库外。只读取这一份文件，不递归扫描素材或凭据。
    if not ledger.TASK_ID.fullmatch(args.task) or not re.fullmatch(r'r[1-9][0-9]{0,8}', args.round):
        raise LocalError('需要有效账本任务号和 r1、r2 等轮次。')
    run_dir = Path(cfg['deliver_dir']) / args.task / args.round
    card = args.card or Path(cfg['cards_dir']) / (args.task + '-' + args.round + '.txt')
    prompt = task_text(card)
    active = ledger.require_card(ledger.fold(ledger.read_events(Path(cfg['ledger_file']))), args.task, active=True)
    # 在账本锁内二次检查状态，独占轮次。任何模型响应都不决定是否验收。
    config.ensure_layout()
    ledger.claim_round(run_dir, require_active=True)
    record = dict(工人='local', 任务编号=args.task, 轮次编号=args.round, 项目=active['项目'],
                  模型=model, 档位='默认', 开始=ledger.utc(), 进程号=os.getpid(),
                  超时秒=args.timeout if args.timeout is not None else cfg.get('local', {}).get('timeout', 120))
    execution.write_json(run_dir / '运行信息.json', record)
    receipt = dict(record, 结果sha256=None, 用量=None, 工具调用数=0, 错误=[],
                   守则sha256=hashlib.sha256(RULE.encode()).hexdigest(),
                   任务卡sha256=hashlib.sha256(prompt.encode()).hexdigest())
    rc = 1
    try:
        result = api.chat(model, RULE + '\n\n' + prompt, max_tokens=maximum)
        data = result['text'].encode('utf-8')
        if len(data) > execution.result_limit():
            raise LocalError('输出超出 WORKER_RESULT_MAX_BYTES 上限。')
        execution.exclusive_write(run_dir / '结果.txt', data)
        receipt.update(结果sha256=hashlib.sha256(data).hexdigest(), 用量=result['usage'] or None)
        rc = 0
    except LocalError as exc:
        receipt['错误'].append(str(exc))
        if '超时' in str(exc):
            rc = 124
    except KeyboardInterrupt:
        receipt['错误'].append('用户中断')
        rc = 130
    except (ValueError, OSError):
        receipt['错误'].append('无法保存本轮结果，请核对目录权限和容量。')
    receipt.update(结束=ledger.utc(), 退出码=rc, 状态='超时' if rc == 124 else ('失败' if rc else '执行完成'))
    execution.write_json(run_dir / '回执.json', receipt)
    if rc:
        print(receipt['错误'][0], file=sys.stderr)
    print(args.task, args.round, receipt['状态'], run_dir / '回执.json')
    return rc


def main(argv=None):
    parser = argparse.ArgumentParser(prog='aw local', description='本机 OpenAI 兼容文本接口，不自动下载模型。')
    sub = parser.add_subparsers(dest='action', required=True)
    for name, help_text in [('doctor', '一键自检，默认不试答'), ('models', '列出该服务的本地模型'),
                            ('ask', '一次问答，不写账本'), ('run', '执行已开卡的文字任务，保留回执')]:
        cmd = sub.add_parser(name, help=help_text)
        endpoint = cmd.add_mutually_exclusive_group()
        endpoint.add_argument('--server', choices=SERVERS)
        endpoint.add_argument('--url', help='HTTP 回环根地址，可带 /v1')
        cmd.add_argument('--model', help='完整模型 ID，含标签')
        cmd.add_argument('--timeout', type=int, help='请求时限，最多 600 秒')
        cmd.add_argument('--max-tokens', type=int)
        if name == 'doctor':
            cmd.add_argument('--live', action='store_true', help='对指定模型发送固定试答，不发送项目数据')
        if name == 'models':
            cmd.add_argument('--json', action='store_true')
        if name == 'ask':
            cmd.add_argument('prompt', help='提示词，或用 - 从标准输入读取')
        if name == 'run':
            cmd.add_argument('task')
            cmd.add_argument('round')
            cmd.add_argument('--card', help='明确指定一份 UTF-8 任务卡，默认位于任务卡目录')
    args = parser.parse_args(argv)
    try:
        cfg = config.load()
        if args.action == 'doctor':
            return doctor(cfg, args)
        api, model, maximum = options(cfg, args)
        if args.action == 'models':
            names = api.models()
            print(json.dumps(names, ensure_ascii=False) if args.json else '\n'.join(names))
            return 0
        if args.action == 'ask':
            prompt = sys.stdin.read(CARD_LIMIT + 1) if args.prompt == '-' else args.prompt
            if len(prompt) > CARD_LIMIT:
                raise LocalError('单次提示词超过大小限制。')
            print(_printable(api.chat(model, prompt, max_tokens=maximum)['text']))
            return 0
        return run(cfg, args, api, model, maximum)
    except FileExistsError:
        print('轮次已占用，未覆盖。请检查该轮回执。', file=sys.stderr)
    except (LocalError, ledger.LedgerError) as exc:
        print(str(exc), file=sys.stderr)
    except (ValueError, OSError, UnicodeError):
        print('无法读取配置或写入本机记录，请检查数据目录。', file=sys.stderr)
    return 1


def worker_main(argv):
    # 与旧 aw run 的位置参数风格对齐，不拼接 shell。
    parser = argparse.ArgumentParser(prog='aw run local')
    for name in ('task', 'round', 'card', 'model'):
        parser.add_argument(name)
    parser.add_argument('seconds', nargs='?', type=int)
    args = parser.parse_args(argv)
    return main(['run', args.task, args.round, '--card', args.card, '--model', args.model] +
                ([] if args.seconds is None else ['--timeout', str(args.seconds)]))
