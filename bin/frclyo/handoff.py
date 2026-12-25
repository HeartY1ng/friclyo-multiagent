"""接手 v1。账本界定任务和周期，机器记录界定执行，备注只作交接线索。"""
from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
import warnings

from . import config, ledger
from .execution import RESULT_LIMIT

# 只借用框架随附的纯读取、轮次排序和进程核对函数。不要初始化看板或后台服务。
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'board/taskboard'))
try:
    import candidate
    import records
    from _task_activity import WORKERS
finally:
    sys.path.pop(0)


LABELS = {'pending': '待派', 'running': '确认运行', 'review': '回执待验',
          'blocked': '卡住', 'reopened': '重开未派', 'verify': '待核实',
          'done': '已结案', 'abandoned': '已放弃'}
ADVICE = {'pending': '先找原负责人核对任务卡与预算，勿重复派活',
          'running': '等待本轮回执，勿重复派活',
          'review': '先独立验收本轮交付，核对并回记录',
          'blocked': '先找原负责人补齐输入，核对解除条件，勿重派',
          'reopened': '沿用原号，先找原负责人确认新轮，勿重派',
          'verify': '先找原负责人核实归属、回执和结果，勿重派',
          'done': '回看结论、验收和并回记录',
          'abandoned': '向原负责人核对放弃记录'}
DECISION = re.compile(r'^(?:(?:等|等待|需|需要|待)(?:用户)?(?:输入|决定|决策|确认)|请示)(?:$|[，。：:（\s])')
SENSITIVE = re.compile(
    r'讨论串|会话|标识符|暗号|指示词|密匙|摘录|节选|原话|原文|'
    r'(?:授权|解锁|开锁|访问|提取|取件|安全|动态|校验|验证|认证|恢复|备用|支付)码|'
    r'chat|thread|conversation|hidden|confidential|sensitive|do.not.share|pass(?:code|phrase)|'
    r'(?:^|[^a-z])(?:id|pin|otp|bash|cat|ls|mv|cp|open|aw|git|node|touch|make|osascript|printf)(?:$|[^a-z])',
    re.I | re.ASCII)
COMMAND = re.compile(r'(?:^|[ （(，。、])[a-z][a-z0-9_.+-]* +\S', re.I | re.ASCII)
MACHINE = ('运行信息.json', '回执.json')


class QueryError(Exception):
    """只包含固定提示和行号。"""


def short(value, *, role=False):
    """整字段放行或留空，不截断可疑字段，也不把清洗后的文本作为关联键。"""
    if not isinstance(value, str) or not re.fullmatch(
            r'[a-zA-Z0-9\u3400-\u9fff][a-zA-Z0-9\u3400-\u9fff ._+（）()、，。·-]{0,59}', value):
        return ''
    # 角色只收紧凑称谓。“对话”仅可作一次后缀，前缀仍须通过完整短字段检查。
    if role and not re.fullmatch(r'[a-zA-Z0-9\u3400-\u9fff_.·-]{1,24}', value):
        return ''
    check = value.removesuffix('对话') if role else value
    if SENSITIVE.search(value) or COMMAND.search(value) or not records.safe_topic(check):
        return ''
    return value


def registered_role(value):
    """仅为项目登记识别带空格的短称谓，原串用于展示和比对。"""
    if not isinstance(value, str) or ' ' not in value:
        return short(value, role=True)
    # 英文名须大写开头，后接中文称谓。仍检查完整字段中的命令词和隐私内容。
    if len(value) > 24 or not re.fullmatch(
            r'(?:[A-Z][A-Za-z0-9]*|[\u3400-\u9fff]+) (?:· )?[\u3400-\u9fff]+', value):
        return ''
    if SENSITIVE.search(value) or not records.safe_topic(value.removesuffix('对话')):
        return ''
    return value


def identifier(value):
    if not isinstance(value, str) or not value.isascii():
        return False
    return bool(ledger.TASK_ID.fullmatch(value) or
                (records.ROUND.fullmatch(value) and short(value.lstrip('_'))))


def dated_component(part, *, directory):
    """仅在目录后缀和任务卡编号中豁免一个有效日期，其余内容仍按短文字检查。"""
    if len(part) > 60:
        return False
    if directory:
        label, _, day = part.rpartition('-')
        # 数字接日期仍可能是以连字符分隔的长号码。
        if not short(label) or label[-1].isdigit():
            return False
        check = label + '-0'
    else:
        match = re.fullmatch(rf'({records.STANDARD.pattern})-({records.ROUND.pattern})', part)
        if not match or not short(match[2].lstrip('_')):
            return False
        source, day, tail = part.split('-', 2)
        check = f'{source}-0-{tail}'
    if not re.fullmatch(r'[0-9]{8}', day) or not short(check):
        return False
    try:
        datetime.strptime(day, '%Y%m%d')
    except ValueError:
        return False
    return True


def reference(value):
    """交接所指位置仅作文本，不去解析、打开或执行。"""
    if len(value) > 160:
        return ''
    parts = value.split('/')
    if not 1 <= len(parts) <= 8:
        return ''
    for part in parts[:-1]:
        # 保留分隔符，避免逐段检查漏掉内嵌的系统路径和括号后的绝对路径。
        if records.UNSAFE_TEXT.search(unicodedata.normalize('NFKC', part) + '/'):
            return ''
        if not (identifier(part) or short(part) or dated_component(part, directory=True)):
            return ''
    stem = re.sub(r'\.(?:md|txt|jsonl?|log|csv|pdf)$', '', parts[-1], flags=re.I)
    if identifier(stem) or short(stem):
        return value
    if parts[-1].lower().endswith('.txt') and dated_component(stem, directory=False):
        return value
    return ''


def book_error(line):
    return QueryError('账本第 %d 行损坏或不完整，请核实原记录' % line)


def strict_json(data):
    return json.loads(data.decode('utf-8'), object_pairs_hook=records.unique_object,
                      parse_constant=records.invalid_number)


def check_book_keys(path, key):
    # 公共读层解成字典后已无法辨别同名成员。按相同文件指纹逐行核对，含嵌套对象。
    with candidate.directory(path.parent) as fd, ledger.guard(path):
        data = candidate.read_fixed(fd, path.name, key, sys.maxsize)
    for number, line in enumerate(BytesIO(data), 1):
        try:
            strict_json(line)
        except (ValueError, RecursionError):
            raise book_error(number) from None


def read_cards(path):
    # 不新建根、账本或辅助锁。账本公共读接口只共享已存在的 guard。
    try:
        with candidate.directory(path.parent) as fd:
            key = candidate.file_key(fd, path.name, sys.maxsize, optional=True)
            if key is None:
                return {}
            candidate.file_key(fd, '.账本.guard', sys.maxsize, optional=True)
    except FileNotFoundError:
        return {}
    check_book_keys(path, key)
    try:
        events = ledger.read_events(path)
        for number, event in enumerate(events, 1):
            if not identifier(event['任务']):
                raise book_error(number)
            old = event.get('卡片文件')
            if event['动作'] == '开卡' and isinstance(old, str) and old.startswith('runs/'):
                if Path(old[5:]).is_absolute() or '..' in Path(old[5:]).parts:
                    raise book_error(number)
        cards = ledger.fold(events)
    except UnicodeDecodeError as exc:
        raise book_error(exc.object.count(b'\n', 0, exc.start) + 1) from None
    except ledger.LedgerError as exc:
        match = re.match(r'账本第 (\d+) 行', str(exc))
        if match:
            raise book_error(int(match[1])) from None
        # 公共接口的末行缺 LF 诊断没有行号。
        with candidate.directory(path.parent) as fd:
            data = candidate.read_fixed(fd, path.name, key, sys.maxsize)
        raise book_error(data.count(b'\n') + 1) from None
    with candidate.directory(path.parent) as fd:
        if candidate.file_key(fd, path.name, sys.maxsize) != key:
            raise QueryError('账本读取期间有变更，请重新核实')
    return cards


def metadata(fd, name, key, limit=RESULT_LIMIT):
    if key is None:
        return None
    data = candidate.read_fixed(fd, name, key, limit)
    try:
        value = strict_json(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def project_owners(directory):
    try:
        with candidate.directory(directory) as fd:
            key = candidate.file_key(fd, '项目表.json', records.PROJECT_LIMIT, optional=True)
            if key is None:
                return {}
            try:
                table = metadata(fd, '项目表.json', key, records.PROJECT_LIMIT).get('项目')
            except FileNotFoundError:
                raise QueryError('项目登记读取期间有变更，请重新核实') from None
    except FileNotFoundError:
        return {}
    if not isinstance(table, dict):
        return None
    return {name: row.get('负责对话') if isinstance(row, dict) else None
            for name, row in table.items()}


def cycle(events):
    # 解除卡住保留交接。只有终结后恢复才切断上一周期。
    start = 0
    for i, event in enumerate(events):
        if event['动作'] == '恢复' and events[i - 1]['动作'] in ledger.TERMINAL:
            start = i
    former = set()
    for event in events[:start]:
        if event['动作'] in ('恢复', '完成', '放弃') and isinstance(event.get('轮次'), str):
            former.add(event['轮次'])
        if (event['动作'] == '备注' and event['内容'].startswith('回执例外：')
                and isinstance(event.get('轮次清单'), list)):
            former.update(n for n in event['轮次清单'] if isinstance(n, str))
    return events[start:], former


def transfer(events, issues, registered):
    for event in reversed(events):
        if event['动作'] != '备注':
            continue
        text = event['内容']
        if not text.startswith('交接｜'):
            continue
        raw = text.split('｜')
        fields = [field.strip(' ') for field in raw]
        if len(fields) != 5 or not all(fields) or not text.isprintable():
            if '交接格式不完整，待核实' not in issues:
                issues.append('交接格式不完整，待核实')
            continue
        _, who, progress, todo, ref = fields
        owner = registered if raw[1] == registered else short(who, role=True)
        note = dict(owner=owner, progress=short(progress),
                    next=short(todo), evidence=reference(ref))
        if not all(note.values()):
            issues.append('交接含受限字段，已隐去，待核实')
        return note, event['时间']
    return None, ''


def ownership(card, owners, events, issues):
    project = short(card['项目'])
    registered = registered_role((owners or {}).get(project)) if project else ''
    note, when = transfer(events, issues, registered)
    dispatcher = registered if card['派活人'] == registered else short(card['派活人'], role=True)
    if owners is None:
        issues.append('项目表格式异常，登记待核实')
    elif not registered:
        issues.append('项目负责对话未登记或不可展示')
    if card['派活人'] and not dispatcher:
        issues.append('原派活人已隐去')
    if note and note['owner'] and registered and note['owner'] != registered:
        issues.append('交接人与项目登记不一致，归属待核实')
    # 派活人只说明历史来源。交接人被隐去时也不以默认登记冒充。
    owner = note['owner'] if note else registered
    if not owner:
        issues.append('当前负责人待核实')
    return dict(project=project, owner=owner, project_owner=registered, dispatcher=dispatcher,
                handoff=note, handoff_at=when)


def stamp(value):
    return candidate.logic.panel_timestamp(value)


def utc(value):
    if value is None:
        return ''
    return datetime.fromtimestamp(value, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def machine_keys(fd):
    return tuple(candidate.file_key(fd, name, RESULT_LIMIT, optional=True) for name in MACHINE)


def read_round(fd, name):
    keys = machine_keys(fd)
    if not any(keys) and not re.fullmatch(r'r[0-9]+', name):
        return None  # 普通资料目录不算命名轮。
    files = {label: key[2] for label, key in zip(MACHINE, keys) if key}
    # 正文只核对固定文件的身份和大小，绝不打开。
    refs = {label: candidate.file_key(fd, label, sys.maxsize, optional=True)
            for label in ('任务.txt', '结果.txt', 'events.jsonl')}
    files.update((label, key[2]) for label, key in refs.items() if key)
    # 仅有目录、输入、任务草稿或空输出的占位不能挤掉实轮。
    if not any(keys) and not (files.get('结果.txt') or files.get('events.jsonl')):
        return None
    info, receipt = (metadata(fd, label, key) for label, key in zip(MACHINE, keys))
    starts = {stamp(row.get('开始')) for row in (info, receipt) if row and '开始' in row}
    return dict(name=name, info=info, receipt=receipt, files=files, keys=keys,
                result_key=refs['结果.txt'], starts=starts - {None},
                start=next(iter(starts)) if len(starts) == 1 else None,
                end=stamp((receipt or {}).get('结束')))


def round_refs(task, row):
    return ['交付/%s/%s/%s' % (task, row['name'], label) for label in row['files']]


def latest(directory, events, former, issues, evidence):
    """实轮按编号比较，混合命名轮按实录开始比较。绝不用到达时间或目录时间。"""
    try:
        with candidate.directory(directory) as fd:
            with os.scandir(fd) as listing:
                names = []
                for entry in listing:
                    if not records.ROUND.fullmatch(entry.name) or entry.name in former:
                        continue
                    if entry.is_symlink():
                        raise QueryError('轮次目录含链接，无法安全读取')
                    if entry.is_dir(follow_symlinks=False):
                        names.append(entry.name)
    except FileNotFoundError:
        return None
    reopening = events[0]['动作'] == '恢复'
    anchor = events[0].get('轮次') if reopening else None
    boundary = candidate.logic.parse_iso(events[0]['时间'])
    closed = (candidate.logic.parse_iso(events[-1]['时间'])
              if events[-1]['动作'] in ledger.TERMINAL else None)
    numeric, contenders = [], []
    for name in sorted(names):
        with candidate.directory(directory / name) as fd:
            row = read_round(fd, name)
        if not row:
            continue
        if not identifier(name):
            issues.append('轮名受限，轮次待核实')
            return None
        times = row['starts'] | ({row['end']} - {None})
        if closed is not None and any(t > closed for t in times):
            issues.append('存在晚于账本结案或放弃时间的轮次记录，已隔离，待核实')
            continue
        if reopening and name != anchor:
            numbered = re.fullmatch(r'r[0-9]+', anchor) and re.fullmatch(r'r[0-9]+', name)
            if numbered and int(name[1:]) < int(anchor[1:]):
                continue
            # 旧回执可以很晚才结束。两份开始实录分别判界，不能把冲突合成“没有开始”。
            if row['starts'] and max(row['starts']) < boundary:
                continue
            if not row['starts'] and (not numbered or (times and max(times) < boundary)):
                continue
        problem = ''
        if row['starts'] and row['start'] is None:
            problem = '运行登记与回执的开始时间冲突，最新轮待核实'
        elif reopening and name != anchor and row['start'] == boundary:
            problem = '未指定轮与恢复同秒开始，归属待核实'
        elif reopening and name != anchor and row['start'] is None:
            problem = '后续轮缺少明确开始时间，归属待核实'
        elif any(t < boundary for t in times):
            problem = '指定轮的时间早于重开，归属待核实' if reopening else '轮次时间早于开卡，归属待核实'
        if problem and closed is not None:
            issues.append(problem)
            continue
        row['time_issue'] = problem
        if re.fullmatch(r'r[0-9]+', name):
            numeric.append(row)
        else:
            contenders.append(row)
    if numeric:
        contenders.append(max(numeric, key=lambda r: candidate.logic.round_order(r['name'])))
    # 先按轮号排除已经被后续实轮取代的候选。最新候选有疑点时只留位置，不退回旧轮。
    for row in contenders:
        if row['time_issue']:
            issues.append(row['time_issue'])
            evidence.extend(round_refs(directory.name, row))
            return None
    if len(contenders) > 1:
        if any(r['start'] is None for r in contenders):
            issues.append('命名轮缺少可比较的开始时间，最新轮待核实')
            return None
        contenders.sort(key=lambda r: r['start'], reverse=True)
        if contenders[0]['start'] == contenders[1]['start']:
            issues.append('多轮同时开始，最新轮待核实')
            return None
    return contenders[0] if contenders else None


def execution(card, row, issues):
    task = card['任务']
    name, info, receipt = row['name'], row['info'], row['receipt']
    if info == {} or receipt == {}:
        issues.append('运行信息或回执无效，待核实')
        return 'verify', ''
    if not all(records.belongs(r, task, name) for r in (info, receipt) if r):
        issues.append('运行信息或回执的任务、轮次身份不符')
        return 'verify', ''
    if receipt and (receipt.get('任务编号') != task or receipt.get('轮次编号') != name):
        issues.append('回执缺少任务编号或轮次编号，归属待核实')
        return 'verify', ''
    projects = [r.get('项目') for r in (info, receipt) if r]
    if card['项目'].strip() and any(isinstance(p, str) and p.strip() and p != card['项目'] for p in projects):
        issues.append('运行登记或回执的项目与账本不一致，归属待核实')
        return 'verify', ''
    if info and receipt and any(k in info and k in receipt and info[k] != receipt[k]
                                for k in ('工人', '模型')):
        issues.append('运行登记与回执不一致，待核实')
        return 'verify', ''
    if (any(r and '开始' in r and row['start'] is None for r in (info, receipt))
            or (receipt and '结束' in receipt and row['end'] is None)
            or (row['start'] is not None and row['end'] is not None and row['start'] > row['end'])):
        issues.append('实录时间冲突，待核实')
        return 'verify', ''
    if receipt is None:
        issues.append('缺少回执')
        # 只对当前在途登记探测。固定入口同时核对脚本、任务、轮次和工人。
        if (card['状态'] == '开卡' and info and info.get('工人') in WORKERS and row['start'] is not None
                and not any(k in info for k in ('结束', '退出码'))
                and info.get('状态') in (None, '运行中', '进行中')
                and candidate.proc_alive(info.get('进程号'), task, name, info['工人']) is True):
            return 'running', '已核对本轮进程'
        issues.append('进程归属或退出情况待核实')
        return 'verify', ''
    status = receipt.get('状态')
    code = receipt.get('退出码')
    if receipt.get('进程组已回收') is False:
        issues.append('进程组退出未确认，勿重派')
        return 'verify', ''
    if code is not None and (type(code) is not int or (code == 0) != (status == '执行完成')):
        issues.append('回执状态与退出码不符')
        return 'verify', ''
    if status in ('失败', '超时', '准备失败', '网络中断', '中断', '执行失败', '运行失败'):
        issues.append('本轮执行异常，先核对回执及已有产物')
        return 'blocked', status
    if status != '执行完成' or receipt.get('错误'):
        issues.append('回执状态不明或存在矛盾，待核实')
        return 'verify', ''
    missing = []
    if code is None:
        missing.append('退出码')
    if not row['files'].get('结果.txt'):
        missing.append('非空结果')
    if row['start'] is None or row['end'] is None:
        missing.append('完整起止时间')
    if missing:
        issues.append('完成回执缺少' + '、'.join(missing) + '，交付完整性待核实')
        return 'verify', ''
    if receipt.get('需输入') is True or receipt.get('需要输入') is True:
        return 'blocked', '待决定'
    return 'review', '执行完成'


def card_index(directory, ids):
    """只按固定目录中的文件名定位，不打开卡片。子卡不能算作总卡的命名轮。"""
    index = defaultdict(list)
    try:
        with candidate.directory(directory) as fd, os.scandir(fd) as entries:
            for entry in entries:
                if not entry.name.endswith('.txt') or not entry.is_file(follow_symlinks=False):
                    continue
                stem = entry.name[:-4]
                key = stem
                while key:
                    if key in ids:
                        index[key].append(entry.name)
                        break
                    if ledger.TASK_ID.fullmatch(key):
                        break
                    key = key.rpartition('-')[0]
    except FileNotFoundError:
        pass
    return index


def locate_card(card, directory, names, name, events, issues):
    task = card['任务']
    target = name or (events[0].get('轮次') if events[0]['动作'] == '恢复' else '')
    if target:
        names = [n for n in names if n == task + '-' + target + '.txt']
    declared = card.get('卡片文件')
    if isinstance(declared, str) and declared and events[0]['动作'] == '开卡':
        matches = [n for n in names if declared in (n, '任务卡/' + n, str(directory / n))]
        if matches:
            names = matches
    if len(names) > 1:
        issues.append('任务卡存在多个候选，归属待核实')
    elif len(names) == 1:
        suffix = names[0][len(task):-4]
        if not suffix or identifier(suffix[1:]):
            return '任务卡/' + names[0]
        issues.append('任务卡文件名受限，待核实')
    else:
        issues.append('未找到对应任务卡')
    return ''


def describe(card, owners, cards_dir, names, deliver, children):
    task = card['任务']
    issues = []
    events, former = cycle(card['事件'])
    facts = ownership(card, owners, events, issues)
    source = card['来源'] if re.fullmatch('[A-Z]{2}', card['来源']) else ''
    if not source:
        issues.append('来源缺失或不明确，保留原号，待核实')
    title = short(card['标题'])
    if not title or not facts['project']:
        issues.append('项目或标题缺失或已隐去')
    parent = card['父任务'] if identifier(card['父任务']) else ''
    if card['父任务'] and not parent:
        issues.append('父任务号待核实')

    evidence = ['账本.jsonl']
    if facts['project_owner']:
        evidence.append('配置/项目表.json')
    directory = deliver / task
    before = len(issues)
    row = latest(directory, events, former, issues, evidence)
    unresolved = not row and len(issues) != before
    name, start, end, machine = '', '', '', ''
    state = 'reopened' if events[0]['动作'] == '恢复' else 'pending'
    if row:
        name = row['name']
        state, machine = execution(card, row, issues)
        # 探针运行期间回执可能刚刚写入。拒绝输出失效的运行判断。
        with candidate.directory(directory / name) as fd:
            if (machine_keys(fd) != row['keys'] or
                    candidate.file_key(fd, '结果.txt', sys.maxsize, optional=True) != row['result_key']):
                raise QueryError('轮次记录读取期间有变更，请重新核实')
        if machine or (row['receipt'] is None and row['info'] and records.belongs(row['info'], task, name)):
            start, end = utc(row['start']), utc(row['end'])
        evidence.extend(round_refs(task, row))
        # 目录名和任务卡不能单独反证他号实录。保留核查位置，不认作本号实轮。
        records_here = [r for r in (row['info'], row['receipt']) if r]
        if records_here and not any(records.belongs(r, task, name) for r in records_here):
            name = ''
            unresolved = True
    elif unresolved:
        state = 'verify'
        if not any(ref.startswith('交付/') for ref in evidence):
            evidence.append('交付/' + task)
    elif state == 'reopened':
        issues.append('重开后尚无可确认的新轮记录')
    elif children:
        state = 'verify'
        issues.append('总卡无独立执行轮，请按子任务逐项核实')
    elif card['状态'] in ledger.TERMINAL:
        issues.append('未找到本周期执行轮与回执，请核实终结依据')
    elif not source:
        state = 'verify'

    # 排除跨周期或错配轮后，不能再按唯一文件名回填该轮任务卡。
    path = '' if unresolved else locate_card(card, cards_dir, names, name, events, issues)
    if path:
        evidence.append(path)
    waiting = (card['状态'] == '卡住' and DECISION.match(card['原因'].strip()) is not None
               or machine == '待决定')
    # 生命周期由账本决定。执行完成不产生验收结论，交接不能解除卡住。
    state = {'卡住': 'blocked', '完成': 'done', '放弃': 'abandoned'}.get(card['状态'], state)
    advice = ADVICE[state]
    if state == 'blocked':
        if waiting:
            advice = '待决定，先向原负责人核对所缺输入，勿重派'
        elif machine and machine != '执行完成':
            advice = '先找原负责人核实失败原因与进程退出情况，勿重派'
    elif state == 'verify' and children and not row:
        advice = '先找原负责人核对子任务与集成记录，勿重派'
    timeline = [dict(action=e['动作'], time=e['时间']) for e in card['事件'] if e['动作'] != '备注']
    return dict(id=task, title=title, source=source, parent=parent, children=children,
                state=state, round=name, next=advice, evidence=evidence, warnings=issues,
                conclusion=card['结论'] if state == 'done' else '', machine=machine,
                started_at=start, ended_at=end, timeline=timeline, **facts)


def query(task):
    # 通过公共库一次性取派生路径。旧字段告警不应带出解释器的绝对源码路径。
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        path = config.config_file()
        try:
            with candidate.directory(path.parent) as fd:
                candidate.file_key(fd, path.name, sys.maxsize, optional=True)
        except FileNotFoundError:
            pass
        cfg = config.load()
        cards = read_cards(Path(cfg['ledger_file']))
    if task and task not in cards:
        raise QueryError('未找到该任务号，请核对原号和数据根')
    selected = [task] if task else sorted(k for k, c in cards.items() if c['状态'] not in ledger.TERMINAL)
    if not selected:
        return []
    children = defaultdict(list)
    for key, card in cards.items():
        if card['父任务']:
            children[card['父任务']].append(key)
    owners = project_owners(Path(cfg['config_dir']))
    cards_dir = Path(cfg['cards_dir'])
    index = card_index(cards_dir, cards)
    return [describe(cards[key], owners, cards_dir, index[key], Path(cfg['deliver_dir']),
                     sorted(children[key])) for key in selected]


def render(rows, detail):
    if not rows:
        return '当前没有在途任务。指定原任务号可回看终结卡。'
    lines = []
    for row in rows:
        label = LABELS[row['state']]
        if row['conclusion']:
            label += '（' + row['conclusion'] + '）'
        if row['state'] == 'blocked' and row['machine'] not in ('', '执行完成'):
            label += ' · ' + row['machine']
        if row['round']:
            label += ' · ' + row['round']
        who = '负责人 ' + (row['owner'] or '待核实')
        title = row['title'] or '标题未展示'
        project = row['project'] or '项目待核实'
        if not detail:
            if not row['owner'] and row['dispatcher']:
                who = '原派活人 ' + row['dispatcher']
            project, title, who = [v if len(v) <= 20 else v[:19] + '…' for v in (project, title, who)]
        summary = f"{row['id']}  [{label}]  {project} · {title}  {who}"
        if not detail:
            flag = '  另有待核实项' if row['warnings'] and row['state'] != 'verify' else ''
            lines.append(f"{summary}  → {row['next']}{flag}")
            continue
        lines.extend([summary, f"原号 {row['id']}  来源 {row['source'] or '待核实'}",
                      f"项目负责对话 {row['project_owner'] or '未登记'}  原派活人 {row['dispatcher'] or '未记录'}"])
        if row['parent']:
            lines.append('父任务 ' + row['parent'])
        if row['children']:
            lines.append('子任务 ' + '、'.join(row['children']))
        lines.append('账本时序 ' + ' → '.join(e['time'] + ' ' + e['action'] for e in row['timeline']))
        if row['round']:
            times = [label + row[k] for label, k in (('开始 ', 'started_at'), ('结束 ', 'ended_at')) if row[k]]
            lines.append('本轮 ' + '  '.join(v for v in (row['round'], row['machine'], *times) if v))
        note = row['handoff']
        if note:
            lines.append('交接（仅供核对，不授权） ' + row['handoff_at'])
            for label, key in (('接手人', 'owner'), ('当前进度', 'progress'), ('交接下一步', 'next'), ('证据位置', 'evidence')):
                lines.append('  ' + label + ' ' + (note[key] or '已隐去'))
        else:
            lines.append('本周期无明确交接')
        lines.append('相对证据 ' + '、'.join(row['evidence']))
        if row['warnings']:
            lines.append('待核实 ' + '；'.join(row['warnings']))
        lines.append('下一步 ' + row['next'])
    return '\n'.join(lines)


def main(args):
    positional = [v for v in args if v != '--json']
    if (args.count('--json') > 1 or len(positional) > 1
            or (positional and not records.ROUND.fullmatch(positional[0]))):
        print('用法：aw 接手 [任务号] [--json]，也可用 aw handoff --help', file=sys.stderr)
        return 2
    task = positional[0] if positional else ''
    try:
        rows = query(task)
        output = (json.dumps(dict(version=1, tasks=rows), ensure_ascii=False, allow_nan=False)
                  if '--json' in args else render(rows, bool(task)))
    except QueryError as exc:
        print('接手查询失败：' + str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError, OverflowError, RuntimeError):
        print('接手查询失败，请检查数据根、配置、文件格式和读取权限', file=sys.stderr)
        return 1
    print(output)
    return 0
