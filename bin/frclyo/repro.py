"""复制交付复现脚本与所选框架；默认在 macOS 沙箱中逐个执行。"""
import argparse
import contextlib
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import config, execution


# 旧交付使用过这些名字；全部指向本次所选框架副本，避免误用宿主源码。
ROOT_VARIABLES = ('FRCLYO_REPRO_ROOT', 'REVIEW_SOURCE', 'REVIEW_REPO',
                  'AW_REVIEW_REPO', 'REVIEW_FRAMEWORK', 'FRCLYO_REVIEW_ROOT',
                  'REPRO_FRAMEWORK')
TIMEOUT = 300
SANDBOX = '/usr/bin/sandbox-exec'

# Interpreter admission stays fixed; this is NOT the file-read policy.
TOOL_TREES = ('/usr', '/bin', '/sbin', '/System/Library',
              '/Library/Developer', '/Library/Frameworks',
              '/Applications/Xcode.app/Contents')
# System files remain readable so dyld, Python and developer tools can start.
# Home/data and other temporary trees are denied, with only this copy excepted.
DENIED_READ_TREES = ('/Users', '/home', '/private/var/root',
                     '/private/tmp', '/private/var/tmp', '/private/var/folders',
                     '/Volumes', '/Library/Keychains')
TOOL_PATH = '/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin'
DEVELOPER_DIRS = ('/Applications/Xcode.app/Contents/Developer',
                  '/Library/Developer/CommandLineTools')
UNSANDBOXED_WARNING = ('!!! 警告：测试代码将以你的权限运行、可读你的文件、可联网。'
                       '测试代码将直接在本机运行（--不套沙箱 / --no-sandbox）!!!')


class ReproError(Exception):
    """可向用户显示的准备错误，不包含配置或凭据内容。"""


def component(value):
    """沿用执行入口的任务/轮次字符范围，不让参数变成任意路径。"""
    if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise argparse.ArgumentTypeError('任务和轮次只能含英文字母、数字、下划线和连字符')
    return value


def test_name(value):
    """允许完整文件名或省略 .py；只做精确选择，不解释通配符。"""
    name = value if value.endswith('.py') else value + '.py'
    if not re.fullmatch(r'test_[^/\\\x00-\x1f\x7f]+\.py', name):
        raise argparse.ArgumentTypeError('测试名须为 test_名字.py，不含目录或通配符')
    if any(char in name for char in '*?[]'):
        raise argparse.ArgumentTypeError('测试名不能含通配符')
    return name


def ordinary_path(root, relative):
    """逐层拒绝链接，避免轮次或日志路径被链接导向其他目录。"""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ReproError('轮次和日志路径不能包含符号链接')
    return path


def copy_tree(source, destination):
    """只复制普通文件和目录；不跟随链接，不打开可能阻塞的管道。"""
    if not stat.S_ISDIR(source.lstat().st_mode):
        raise ReproError('输入和交付必须是普通目录')
    destination.mkdir()
    for source_file in source.iterdir():
        if source_file.name in ('.git', '__pycache__'):
            continue
        target = destination / source_file.name
        mode = source_file.lstat().st_mode
        if stat.S_ISDIR(mode):
            copy_tree(source_file, target)
        elif stat.S_ISREG(mode):
            shutil.copy2(source_file, target, follow_symlinks=False)
        else:
            raise ReproError('输入或交付包含符号链接或特殊文件，未执行测试')


def data_path_aliases(path):
    """Lexical macOS aliases; never enumerate or resolve other users' files."""
    path = Path(path)
    data_volume = Path('/System/Volumes/Data')
    if path.is_relative_to(data_volume):
        path = Path('/') / path.relative_to(data_volume)
    for short, physical in (('/tmp', '/private/tmp'), ('/var', '/private/var')):
        if path.is_relative_to(short):
            path = Path(physical) / path.relative_to(short)
            break
    aliases = {path, data_volume / path.relative_to('/')}
    for short, physical in (('/tmp', '/private/tmp'), ('/var', '/private/var')):
        if path.is_relative_to(physical):
            aliases.add(Path(short) / path.relative_to(physical))
    return aliases


def sandbox_profile(work, data_root=None):
    """Deny user data/other temp trees; retain ordinary system startup reads."""
    work = work.resolve()
    home = Path.home().resolve()
    quote = lambda path: json.dumps(str(path), ensure_ascii=False)
    copies = data_path_aliases(work)
    roots = (*DENIED_READ_TREES, home, work.parent)
    if data_root is not None:
        roots += (Path(data_root).resolve(),)
    blocked = {alias for root in roots for alias in data_path_aliases(root)}
    # resolve/getcwd need metadata; execution.directory() also opens every
    # ancestor with O_RDONLY | O_DIRECTORY. Except these literal directories
    # (including their names/listings), never their subtrees or xattrs.
    ancestors = {parent for copy in copies for parent in copy.parents
                 if any(parent.is_relative_to(root) for root in blocked)} - copies
    exceptions = ['(require-not (subpath %s))' % quote(path)
                  for path in sorted(copies)]
    exceptions += ['(require-not (literal %s))' % quote(path)
                   for path in sorted(ancestors)]
    rules = ['(version 1)', '(allow default)', '(deny network*)']
    rules += ['(deny file-read* (require-all (subpath %s) %s))' %
              (quote(root), ' '.join(exceptions)) for root in sorted(blocked)]
    if ancestors:
        rules.append('(deny file-read-xattr %s)' % ' '.join(
            '(literal %s)' % quote(path) for path in sorted(ancestors)))
    rules += [
        '(deny file-write* (require-all (require-not (subpath %s)) '
        '(require-not (literal "/dev/null"))))' % quote(work),
        '(deny file-write* (subpath %s))' % quote(home),
    ]
    return '\n'.join(rules) + '\n'


def environment(work, framework=None):
    """固定工具路径、全新 HOME 与副本内缓存；不继承宿主环境。"""
    home = work / '.home'
    home.mkdir()
    directories = {
        'XDG_CACHE_HOME': work / '.cache',
        'XDG_CONFIG_HOME': home / '.config',
        'XDG_DATA_HOME': home / '.local/share',
        'XDG_STATE_HOME': home / '.local/state',
        'CLANG_MODULE_CACHE_PATH': work / '.cache/clang',
        'SWIFT_MODULECACHE_PATH': work / '.cache/swift',
        'SWIFTPM_MODULECACHE_OVERRIDE': work / '.cache/swiftpm',
        'LLVM_CACHE_DIR': work / '.cache/llvm',
        'npm_config_cache': work / '.cache/npm',
        'NODE_COMPILE_CACHE': work / '.cache/node',
    }
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    env = {'PATH': TOOL_PATH, 'HOME': str(home), 'CFFIXED_USER_HOME': str(home),
           'TMPDIR': str(work), 'TMP': str(work), 'TEMP': str(work),
           'LANG': 'en_US.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
           'PYTHONNOUSERSITE': '1',
           'FRCLYO_HOME': str(work / '.data'),
           'FRCLYO_CONFIG': str(work / '.data/配置/config.json')}
    env.update({key: str(path) for key, path in directories.items()})
    # No xcode-select or inherited DEVELOPER_DIR/SDKROOT lookup. Other toolchain
    # locations require an explicitly reviewed list change, not an auto-grant.
    env['DEVELOPER_DIR'] = next((path for path in DEVELOPER_DIRS if Path(path).is_dir()),
                                DEVELOPER_DIRS[0])
    env.update({key: str(framework if framework is not None else work / '输入/框架')
                for key in ROOT_VARIABLES})
    return env


def check_execution_mode(no_sandbox, reviewed_tests):
    """CLI and direct callers must explicitly acknowledge host execution."""
    if no_sandbox and not reviewed_tests:
        raise ReproError('拒绝无沙箱执行：请使用默认沙箱；审阅测试代码后，才可同时加 '
                         '--不套沙箱 --我已审阅测试代码 '
                         '(--no-sandbox --i-have-reviewed-test-code)')
    if not no_sandbox and reviewed_tests:
        raise ReproError('--我已审阅测试代码 仅与 --不套沙箱 一起使用')
    if not no_sandbox:
        interpreter = Path(sys.executable).resolve()
        if not any(interpreter.is_relative_to(Path(path)) for path in TOOL_TREES):
            raise ReproError('当前 Python 不在固定工具链读集合内；请用系统或已列出的 '
                             'Python 启动 aw，不能自动扩大读取范围')


def stop_group(process):
    """复用监督器的身份复核和多轮收尾，覆盖已采样的独立会话后代。"""
    return execution.reap_group(process)


@contextlib.contextmanager
def interruption_handlers():
    """让 CLI 的退出信号经过 finally；临时处理器不泄漏到调用者。"""
    previous = {}
    deferred = [False, None]
    def interrupt(signum, frame):
        if deferred[0]:
            deferred[1] = deferred[1] or signum
            return
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)
    def defer():
        deferred[0] = True
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous[sig] = signal.signal(sig, interrupt)
        yield defer
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        # 收尾期间收到的第一次中断延后抛出；已有中断则保留原退出原因。
        if deferred[1] and sys.exc_info()[0] is None:
            deferred[0] = False
            interrupt(deferred[1], None)


@contextlib.contextmanager
def output_pipe():
    """子进程只拿匿名管道写端，不能拿到运行目录的日志描述符。"""
    reader, writer = os.pipe()
    with os.fdopen(reader, 'rb', buffering=0) as source, \
            os.fdopen(writer, 'wb', buffering=0) as sink:
        os.set_blocking(reader, False)
        yield source.fileno(), sink


def drain_output(reader, stream):
    """有界、非阻塞地转存原始字节，持续输出也不能饿死超时/收尾。"""
    for _ in range(128):
        try:
            data = os.read(reader, 65536)
        except BlockingIOError:
            return False
        if not data:
            return True
        stream.write(data)
    return False


def attempt(test, cwd, env, profile, log, seconds):
    """父进程经管道落盘；仅显式无沙箱模式传入 profile=None。"""
    command = [sys.executable, '-B', str(test)]
    if profile is not None:
        command = [SANDBOX, '-p', profile, *command]
    result = {'cwd': str(cwd), 'log': log.name, 'exit_code': None,
              'timed_out': False, 'launch_error': '', 'cleanup_error': ''}
    with log.open('xb') as stream, interruption_handlers() as defer_interrupts, \
            output_pipe() as (reader, writer):
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env,
                                       stdin=subprocess.DEVNULL, stdout=writer,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            result['launch_error'] = ('无法启动 macOS 沙箱：' if profile is not None
                                      else '无法启动测试：') + type(exc).__name__
            stream.write((result['launch_error'] + '\n').encode('utf-8'))
            return result
        try:
            writer.close()  # 父进程不持有写端，后代收尾后才能检测到 EOF。
            descendants = process._frclyo_descendants = execution.Descendants(process)
            deadline = time.monotonic() + max(0, seconds)
            # 在父进程仍活着时持续记录关系；只在收尾时查询会漏掉已重挂的后代。
            interval = 0.05
            eof = False
            while True:
                descendants.sample()
                eof = drain_output(reader, stream)
                remaining = max(0, deadline - time.monotonic())
                try:
                    if not eof:
                        select.select([reader], [], [], min(interval, remaining))
                    process.wait(timeout=min(interval, remaining) if eof else 0)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        result['timed_out'] = True
                        break
                interval = min(1.0, interval * 2)
        finally:
            # 收尾有界；重复中断不能在清理到一半时再次跳出。
            defer_interrupts()
            try:
                if not stop_group(process):
                    result['cleanup_error'] = '未能确认测试进程及后代全部回收'
                    print(result['cleanup_error'], file=sys.stderr)
            finally:
                # 不等遗留写端关闭，避免未回收后代使父进程永远卡在读管道。
                if not drain_output(reader, stream):
                    result['cleanup_error'] += ('；' if result['cleanup_error'] else '') + \
                                               '测试输出管道未结束，日志可能不完整'
                if result['cleanup_error']:
                    stream.write((result['cleanup_error'] + '\n').encode('utf-8'))
        result['exit_code'] = process.returncode
    return result


# 只在当前复现调用内收集人读提示，不把临时标记带入判定、重试或结果对象。
_terminal_hints = ContextVar('terminal_hints', default=None)
_MISSING_DEPENDENCY = '曾报告缺少依赖，需要核实环境'
_INTERRUPT_CODES = (-signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP, 130, 143, 129)


def _skip_missing_module(line):
    """只认 unittest 详细输出中完整的带引号原因，兼容单独成行的 skipped。"""
    # 外层为原因的引号，内层为模块名的引号。前后夹杂说明或模块名不完整时不推断。
    match = re.search(r"""(?:^|\.\.\. )skipped (['"])No module named (['"])([\w.]+)\2\1\Z""", line)
    return (match is not None and match[1] != match[2]
            and all(part.isidentifier() for part in match[3].split('.')))


def _note_output(line, hints, run_size):
    """从现有扫描中提取终端提示，只存固定短语，不保存或转印脚本输出。"""
    # 同一行可能既有跳过，又有缺模块。普通导入失败或找不到文件不能证明缺依赖。
    if (re.search(r"(?:^|\b(?:ModuleNotFoundError|ImportError|ERROR):\s*)No module named ['\"]?[\w.]+", line)
            or line.startswith(('缺少依赖', '缺依赖：', 'Missing dependency:'))):
        hints.add(_MISSING_DEPENDENCY)
    if re.match(r'Ran 0 tests?\b|no tests (?:ran|collected)\b|(?:全部|测试)?未(?:跑|执行|运行)', line, re.I):
        hints.add('有测试未跑')
    if line.startswith(('KeyboardInterrupt', '中断', '被中断', '测试中断', 'InterruptedError:')):
        hints.add('有中断信号')
    if line.startswith(('未完成', '测试未完成', '部分完成')):
        hints.add('测试未完成')
    # 子测试和类初始化都可单独记跳过。即使相邻汇总的数字相等，也不能断言整组未跑。
    skipped = re.search(r'\bskipped=([1-9]\d*)\b', line)
    if skipped or re.search(r'\b[1-9]\d* skipped\b|^SKIP(?:PED)?\b|\.\.\. skipped\b|^跳过', line, re.I):
        hints.add('有测试跳过，覆盖不足')
    if skipped and run_size == skipped[1] and line.startswith('OK ('):
        hints.add('跳过数与用例数相同，是否全跳过待核实')
    if not line:
        return run_size
    ran = re.match(r'Ran ([1-9]\d*) tests? in ', line)
    return ran[1] if ran else None


def inspect_output(log):
    """流式提取诊断；访问拒绝证据保守归为环境受限，不证明产品缺陷。"""
    first = error = ''
    missing = False
    nested_sandbox = False
    access_denied = ''
    traceback_seen = assertion = False
    hints = _terminal_hints.get()
    run_size = None
    with log.open(encoding='utf-8', errors='replace') as stream:
        for raw in stream:
            line = raw.strip()
            # 沿用原读取范围和次数。提示只看每行开头的有限文字，独立于首条诊断。
            if hints is not None:
                if len(line) > 1024:
                    hints.add('长行提示可能不全')
                # 截断处可能恰好是引号，只有完整行才能用来核对跳过原因。
                elif 'skipped ' in line and _skip_missing_module(line):
                    hints.add(_MISSING_DEPENDENCY)
                run_size = _note_output(line[:1024], hints, run_size)
            # unittest 常把捕获的 stderr 接在 AssertionError: … : 后面。
            nested_sandbox = nested_sandbox or bool(re.search(
                r'(?:^|:\s+)(?:sandbox-exec:\s*)?sandbox_apply:\s*Operation not permitted$', line))
            if not access_denied and re.search(
                    r'\bPermissionError\b|\bOperation not permitted\b|\bPermission denied\b',
                    line, re.IGNORECASE):
                access_denied = line
            missing = missing or bool(re.search(r'No module named [\'\"]frclyo(?:\.[^\'\"]+)?[\'\"]', line))
            traceback_seen = traceback_seen or line.startswith('Traceback (most recent call last):')
            assertion = assertion or line.startswith('AssertionError')
            # 仅保留第一条诊断供核查；即使出现 ERROR 也不覆盖退出码。
            is_error = (line.startswith(('ERROR:', 'sandbox-exec:')) or
                        bool(re.search(r'\berrors=[1-9]\d*', line)) or
                        bool(re.match(r'(?:[\w.]+(?:Error|Exception)|KeyboardInterrupt|SystemExit)(?::|$)', line))
                        and not line.startswith('AssertionError'))
            is_failure = line.startswith(('FAIL:', 'AssertionError'))
            if not first and (is_error or is_failure):
                first = line
            if is_error and not error:
                error = line
    if traceback_seen and not assertion and not error:
        error = 'Python 异常回溯；请查看完整输出'
    # 即使执行错误优先或退出码合法，也不丢掉并存的异常与访问限制线索。
    if hints is not None:
        if missing:
            hints.add(_MISSING_DEPENDENCY)
        if nested_sandbox:
            hints.add('沙箱不能嵌套')
        elif access_denied:
            hints.add('访问被拒绝')
        if error and error != access_denied:
            hints.add('输出含异常诊断')
    return {'first': first, 'error': error, 'missing_frclyo': missing,
            'nested_sandbox': nested_sandbox, 'access_denied': access_denied}


def verdict(result, output):
    """执行器错误优先；访问拒绝不作为复现或修复证据。"""
    if result['timed_out']:
        return '测试本身出错', '超时（单个测试总限时 300 秒，含兼容重试）'
    if result['launch_error']:
        return '测试本身出错', result['launch_error']
    if result.get('cleanup_error'):
        return '测试本身出错', result['cleanup_error']
    code = result['exit_code']
    if code is not None and code != 0 and output.get('nested_sandbox'):
        return ('环境受限：沙箱不能嵌套',
                '请在可运行沙箱的宿主验证；确需无沙箱时，审阅代码后同时加 '
                '--不套沙箱 --我已审阅测试代码 '
                '(--no-sandbox --i-have-reviewed-test-code)')
    if output.get('access_denied'):
        return '环境受限：访问被拒绝', output['access_denied']
    if code not in (0, 1):
        return '测试本身出错', output['first'] or '异常退出；请查看完整输出'
    return ('复现' if code == 1 else '没复现'), output['first']


def log_name(name, index):
    """短名沿用旧格式；长名按 UTF-8 字节截短并加摘要，后缀计入上限。"""
    suffix = '.attempt-%d.log' % index
    encoded = name.encode('utf-8')
    if len(encoded) + len(suffix) <= 240:
        return name + suffix
    digest = hashlib.sha256(encoded).hexdigest()
    budget = 240 - len(suffix) - len(digest) - 1
    prefix = encoded[:budget].decode('utf-8', errors='ignore')
    return prefix + '-' + digest + suffix


def run_test(test, work, env, profile, logs):
    """合法退出 0/1 不重跑；非协议退出且缺模块时兼容重试，共用 300 秒。"""
    deadline = time.monotonic() + TIMEOUT
    attempts = []
    for index, cwd in enumerate((work, work / '交付'), 1):
        result = attempt(test, cwd, env, profile,
                         logs / log_name(test.name, index),
                         deadline - time.monotonic())
        output = inspect_output(logs / result['log'])
        attempts.append(result)
        if (not output['missing_frclyo'] or result['exit_code'] in (0, 1) or
                result['timed_out'] or result['launch_error'] or result.get('cleanup_error') or
                output.get('access_denied') or
                output.get('nested_sandbox') or
                time.monotonic() >= deadline):
            break
    decision, first = verdict(result, output)
    return {'test': test.name, 'exit_code': result['exit_code'], 'verdict': decision,
            'first_failure': first, 'attempts': attempts}


def _counts(rows, reproduced):
    """终端解释与原汇总共用同一组计数，中断时只数已有结果。"""
    counts = {name: sum(row['verdict'] == name for row in rows)
              for name in (reproduced, '没复现', '测试本身出错')}
    restricted = sum(row['verdict'].startswith('环境受限：') for row in rows)
    return counts, restricted


def _explain(fixed, rows, hints, counts, restricted, progress=None):
    """只解释已有结果。启动、超时、收尾等信号可并存，不能用一个覆盖另一个。"""
    version = '修复版' if fixed else '原版'
    parts = ['%d 项%s' % (count, name) for name, count in counts.items() if count]
    if restricted:
        parts.append('%d 项环境受限' % restricted)
    # 尝试记录来自内存，不根据测试名、日志名或当前目录另找证据。
    failed_starts = 0
    for row in rows:
        attempts = row.get('attempts', ())
        if attempts and all(item.get('launch_error') for item in attempts):
            failed_starts += 1
        elif any(item.get('launch_error') for item in attempts):
            # 前一次已有执行记录，不能把整个脚本计为未跑。
            hints.add('有重试启动失败')
        for index, attempt_info in enumerate(attempts, 1):
            if attempt_info.get('timed_out'):
                hints.add('测试超时')
            if attempt_info.get('cleanup_error'):
                hints.add('收尾异常，输出可能不完整')
            # 重试完成后仍保留先前的中断线索，末次退出和收集器中断各按原逻辑说明。
            if index < len(attempts) and attempt_info.get('exit_code') in _INTERRUPT_CODES:
                hints.add('先前尝试可能被中断')
        if row['exit_code'] in _INTERRUPT_CODES:
            hints.add('可能被中断')
    if failed_starts:
        scope = '全部' if progress is None and failed_starts == len(rows) else '%d 项' % failed_starts
        parts.append('%s未跑（启动失败）' % scope)
    if progress is not None:
        started, total = progress
        parts.append('收集中断，已收集 %d/%d 项' % (len(rows), total))
        if started > len(rows):
            parts.append('当前项未完成')
        if total > started:
            parts.append('后续 %d 项未跑' % (total - started))
    # 输出将脚本报告与证据限制分开，避免把全跳过时的零退出当作验证结论。
    summary = '，'.join(parts)
    notes = []
    if hints:
        notes.append('、'.join(sorted(hints)))
    if not counts['没复现'] and not counts['仍复现' if fixed else '复现']:
        notes.append('是否复现待核实')
    elif progress is not None or hints or restricted or counts['测试本身出错']:
        notes.append('结论待核实')
    elif fixed:
        notes.append('请继续修复' if counts['仍复现'] else '请对照原版确认用例能触发问题')
    elif counts['没复现']:
        notes.append('请核对没复现的用例能否触发原问题')
    notes.append('收集完成不等于通过')
    # 额外的人读提示不能覆盖原命令的返回码或中断信号。
    with contextlib.suppress(OSError, ValueError):
        print('%s记录：%s。%s。' % (version, summary, '。'.join(notes)), file=sys.stderr)


def reproduce(root, task, round_id, selected=None, framework='输入', no_sandbox=False,
              reviewed_tests=False):
    """只读原轮次，复制到新的临时目录；每次运行的日志独立保留。"""
    check_execution_mode(no_sandbox, reviewed_tests)
    if no_sandbox:
        print(UNSANDBOXED_WARNING, file=sys.stderr, flush=True)
    run = ordinary_path(root, Path('交付') / task / round_id)
    if not run.is_dir():
        raise ReproError('找不到指定轮次目录')
    if not no_sandbox and (sys.platform != 'darwin' or not Path(SANDBOX).is_file()):
        raise ReproError('需要 macOS /usr/bin/sandbox-exec；未执行任何测试')
    if framework in ('输入', '交付'):
        source = ordinary_path(run, Path(framework) / '框架')
    else:
        source = Path(framework).expanduser().absolute()
    if source.is_symlink() or not source.is_dir():
        raise ReproError('所选框架必须是普通目录：' + str(source))
    fixed = framework != '输入'
    # 显式使用已解析的临时父目录；不在权限失败后换目录重试。
    temporary_parent = os.environ['TMPDIR'] if 'TMPDIR' in os.environ else tempfile.gettempdir()
    if not temporary_parent:
        raise ReproError('TMPDIR 不能为空')
    parent = Path(temporary_parent).resolve()
    if parent.is_relative_to(run):
        raise ReproError('TMPDIR 不能位于原轮次内')
    if parent.is_relative_to(Path.home().resolve()):
        raise ReproError('TMPDIR 位于用户家目录内；需要家目录外的宿主临时目录，未运行测试')
    with tempfile.TemporaryDirectory(prefix='frclyo-repro-', dir=parent) as temporary:
        work = Path(temporary).resolve()
        if work.is_relative_to(source.resolve()):
            raise ReproError('临时副本不能位于所选框架内')
        for part in ('输入', '交付'):
            copy_tree(run / part, work / part)
        if framework in ('输入', '交付'):
            copied_framework = work / framework / '框架'
        else:
            copied_framework = work / '指定框架'
            copy_tree(source, copied_framework)
        tests = sorted((work / '交付/复现测试').glob('test_*.py'))
        tests = [test for test in tests if test.is_file()]
        if selected:
            tests = [test for test in tests if test.name == selected]
        if not tests:
            raise ReproError('没有找到匹配的 交付/复现测试/test_*.py')
        # 日志不放进可写沙箱，重复运行也不会覆盖以前的证据。
        log_parent = ordinary_path(root, Path('运行时/复现') / (task + '-' + round_id))
        log_parent.mkdir(parents=True, exist_ok=True)
        logs = Path(tempfile.mkdtemp(prefix='run-', dir=log_parent)).resolve()
        profile = None if no_sandbox else sandbox_profile(work, root)
        if profile is not None:
            (logs / 'sandbox.sb').write_text(profile, encoding='utf-8')
        (logs / 'run.json').write_text(json.dumps({
            'framework': framework, 'framework_source': str(source),
            'framework_copy': str(copied_framework), 'sandbox': not no_sandbox,
            'reviewed_tests': reviewed_tests,
            'expectation': '修复版应全部没复现' if fixed else '原版复现核对',
        }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        env = environment(work, copied_framework)
        rows = []
        print('框架：%s（%s）' % (source, '修复版' if fixed else '原版'), flush=True)
        print('日志：' + str(logs), flush=True)
        # 已进入的测试可能在运行中被打断，只有后面尚未进入的项才能确定未跑。
        reproduced = '仍复现' if fixed else '复现'
        hints = set()
        token = _terminal_hints.set(hints)
        started = 0
        try:
            for started, test in enumerate(tests, 1):
                row = run_test(test, work, env, profile, logs)
                if fixed and row['verdict'] == '复现':
                    row['verdict'] = '仍复现'
                rows.append(row)
                # 每完成一项就保存摘要；后续中断时，已有结果仍然可检查。
                (logs / 'results.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                first = ' '.join(row['first_failure'].split())[:200] or '—'
                name = json.dumps(test.name, ensure_ascii=False)
                print('%s\texit=%s\t%s\t%s' % (name, row['exit_code'], row['verdict'], first), flush=True)
        except (KeyboardInterrupt, SystemExit, OSError, ValueError, ReproError):
            _explain(fixed, rows, hints, *_counts(rows, reproduced), progress=(started, len(tests)))
            raise
        finally:
            _terminal_hints.reset(token)
        counts, restricted = _counts(rows, reproduced)
        print('汇总（%s）：%s %d；没复现 %d；测试本身出错 %d；环境受限 %d' % (
            '修复版应全部没复现' if fixed else '原版复现核对', reproduced,
            counts[reproduced], counts['没复现'], counts['测试本身出错'],
            restricted), flush=True)
        _explain(fixed, rows, hints, counts, restricted)
        # 命令退出码描述收集是否成功；具体是否复现看每个脚本的结果。
        return int(bool(counts['测试本身出错'] or restricted))


def main(args=None):
    """帮助和用法错误无需访问配置；运行仅通过公共接口定位数据根。"""
    parser = argparse.ArgumentParser(prog='aw repro', allow_abbrev=False,
                                     description='在宿主 macOS 沙箱中复现指定轮次的测试（中文：复现）')
    parser.add_argument('task', type=component, metavar='任务')
    parser.add_argument('round', type=component, metavar='轮')
    parser.add_argument('--测试', '--test', dest='selected', type=test_name, metavar='名字')
    parser.add_argument('--框架', '--framework', default='输入', dest='framework',
                        metavar='输入|交付|路径', help='所测框架树，默认输入；交付或路径按修复版汇总')
    parser.add_argument('--不套沙箱', '--no-sandbox', action='store_true', dest='no_sandbox',
                        help='须同时加 --我已审阅测试代码；测试以你的权限运行，可读你的文件、可联网')
    parser.add_argument('--我已审阅测试代码', '--i-have-reviewed-test-code',
                        action='store_true', dest='reviewed_tests',
                        help='确认已审阅测试代码；仅与 --不套沙箱 一起使用')
    options = parser.parse_args(args)
    try:
        check_execution_mode(options.no_sandbox, options.reviewed_tests)
        return reproduce(config.root_dir(), options.task, options.round, options.selected,
                         options.framework, options.no_sandbox, options.reviewed_tests)
    except ReproError as exc:
        print('复现未完成：' + str(exc), file=sys.stderr)
        # 参数已解析，但准备条件不满足，不能据此给出复现结论。
        print('%s：测试未跑，结论待核实。' % ('原版' if options.framework == '输入' else '修复版'),
              file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print('复现未完成：文件或数据根不可用（' + type(exc).__name__ + '）', file=sys.stderr)
        # 文件错误也可能发生在收集中途，此时不能断言全部未跑。
        print('执行情况待核实，请检查已有结果和未跑项。', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
