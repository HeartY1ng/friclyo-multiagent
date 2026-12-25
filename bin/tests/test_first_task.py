"""首件任务离线回归。用假账本、假编辑器和假模型清单核对文档中的原命令。"""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
AW = ROOT / 'bin/aw'
TASK = 'CL-20261101-05'
GUIDE = 'docs/一张产品卡.md'


class FirstTaskTests(unittest.TestCase):
    def setUp(self):
        # 特意让两种引号与空格同时出现在卡、素材和队列路径中。
        tmp = tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve())
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.data = self.base / '数据 "甲" 和 \'乙\''
        self.cards = self.data / '任务卡'
        self.cards.mkdir(parents=True)
        self.package = self.base / '输入 包'
        self.package.mkdir()
        (self.package / '开发集').write_text('本轮', encoding='utf-8')
        self.cfg = self.base / 'fake.json'
        self.cfg.write_text('{}', encoding='utf-8')
        self.env = dict(os.environ, FRCLYO_HOME=str(self.data), FRCLYO_CONFIG=str(self.cfg))
        self.ledger = self.data / '账本.jsonl'
        row = dict(动作='开卡', 时间='2026-11-01T00:00:00Z', 任务=TASK, 来源='CL',
                   项目='补词', 标题='保留<项目>', 派活人='测试', 父任务='')
        self.ledger.write_text(json.dumps(row) + '\n', encoding='utf-8')

    def invoke(self, *args):
        # 仅供帮助和新建草稿使用，进程只访问临时数据根。
        return subprocess.run([sys.executable, '-B', str(AW), *args], env=self.env,
                              cwd=self.base, text=True, capture_output=True, timeout=15)

    def test_help_links_to_example_without_loading_data(self):
        # 损坏的假配置和账本不能妨碍新手查看任一级帮助。
        self.cfg.write_text('{', encoding='utf-8')
        self.ledger.write_text('{', encoding='utf-8')
        for args in [('帮助',), ('help',), ('card', '--help'), ('卡', '新建', '--help')]:
            with self.subTest(args=args):
                result = self.invoke(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(GUIDE, result.stdout)
                self.assertIn('待填草稿', result.stdout)
                if len(args) == 1:
                    self.assertIn('aw 派活 "$QUEUE" --并行 1 --试跑', result.stdout)
                else:
                    for term in ('原编号', '只输出路径', '找bug', '修复', '改动审查', '实验', '只选一个环节'):
                        self.assertIn(term, result.stdout)
        self.assertEqual(list(self.cards.iterdir()), [])

    def test_draft_checklists_keep_original_number_and_substitutions(self):
        # 每种卡有自己的填写责任。标题里的占位符、可选分类及示例按原样保留。
        fields = {'找bug': ('框架版本', '文件清单', '可靠性主题'),
                  '修复': ('临时编号', '正式编号', '复现测试', '白名单', '起点'),
                  '改动审查': ('基线', '差异', '审查轮次', '相关正式编号'),
                  '实验': ('出题、匿名审查、判分只选一个环节', '比较项', '验收指标', '产物')}
        before = self.ledger.read_bytes()
        for index, (name, terms) in enumerate(fields.items(), 1):
            with self.subTest(template=name):
                rnd = 'r%d' % index
                target = self.cards / (TASK + '-' + rnd + '.txt')
                result = self.invoke('卡', '新建', name, TASK, '--轮', rnd)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, str(target) + '\n')
                text = target.read_text(encoding='utf-8')
                self.assertEqual(text.splitlines()[:2], ['项目：补词', f'# 任务卡：{TASK}（{rnd}）：保留<项目>'])
                header = text.split('## 风险与执行', 1)[0]
                for item in ('待填草稿', '共同必填', '预算', name + '必填', *terms):
                    self.assertIn(item, header)
                self.assertIn('本卡轮次为 ' + rnd + '。', text)
                self.assertIn('<Cx>', text)
                self.assertIn('<本轮目录>/输入/框架', text)
        self.assertEqual(self.ledger.read_bytes(), before)

    def steps(self):
        # 只取首次路径，正式命令必须单列。保留原 shell 引用、换行和失败短路。
        page = (ROOT / GUIDE).read_text(encoding='utf-8')
        first, formal = page.split('## 确认后再正式派活', 1)
        blocks = re.findall(r'```sh\n(.*?)\n```', first, re.S)
        self.assertEqual(len(blocks), 5)
        self.assertEqual([line for block in blocks for line in block.splitlines()
                          if line.startswith('aw 派活 ')], ['aw 派活 "$QUEUE" --并行 1 --试跑'])
        self.assertIn('aw 派活 "$QUEUE" --并行 1\n', formal)
        return blocks

    def example(self, *blocks):
        # 只允许账本开卡或查询下一轮。先截取派活实参，再交给带替身的原入口。
        shell = r'''
python3() { "$PYTHON" -B "$@"; }
fake_editor() { printf '项目：补词\n' > "$1"; }
aw() {
    case "$1/$2" in
        ledger/开卡|ledger/下一轮) python3 "$AW" "$@" ;;
        派活/*) printf '%s\n' "$@" ;;
        *) return 99 ;;
    esac
}
'''
        env = dict(self.env, AW=str(AW), PYTHON=sys.executable, EDITOR='fake_editor',
                   ID=TASK, WORK=str(self.data), SOURCE='CX', BRAIN='测试',
                   PACKAGE=str(self.package), MODEL='fixture', LEVEL='high')
        return subprocess.run(['/bin/bash', '-c', shell + '\n'.join(blocks)], cwd=self.base,
                              env=env, text=True, capture_output=True, timeout=15)

    def test_new_task_uses_number_allocated_by_ledger(self):
        # 只在假账本中开新卡，核对命令输出的编号与实际路径。
        result = self.example(*self.steps())
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(self.ledger.read_text(encoding='utf-8').splitlines()[-1])['任务']
        self.assertTrue(task.startswith('CX-'))
        printed, *args = result.stdout.splitlines()
        self.assertEqual(printed, task)
        self.check_dry_run(task, 'r1', args)

    def test_existing_task_dry_run_reads_only_current_round(self):
        # 交付目录占用 r1，素材保留旧轮。续办必须沿用原号并只指向 r2。
        (self.data / '交付' / TASK / 'r1').mkdir(parents=True)
        assets = self.data / '素材' / TASK
        (assets / 'r1').mkdir(parents=True)
        (assets / 'r1/开发集').write_text('旧轮', encoding='utf-8')
        before = self.ledger.read_bytes()
        result = self.example(*self.steps()[1:])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_dry_run(TASK, 'r2', result.stdout.splitlines())
        self.assertEqual(self.ledger.read_bytes(), before)

    def check_dry_run(self, task, rnd, args):
        # 既验证原始队列，也验证预检补齐默认开关后的单项计划。
        before = self.ledger.read_bytes()
        queue = self.cards / f'{task}-{rnd}.queue.json'
        source = self.data / '素材' / task / rnd
        self.assertEqual(args, ['派活', str(queue), '--并行', '1', '--试跑'])
        expected = dict(任务=task, 轮=rnd, 卡=str(self.cards / f'{task}-{rnd}.txt'),
                        输入=str(source), 工人='codex', 模型='fixture', 档位='high', 超时=3600, 快速档=0)
        self.assertEqual(json.loads(queue.read_text(encoding='utf-8')), [expected])
        self.assertEqual((source / '开发集').read_text(encoding='utf-8'), '本轮')
        self.check_plan(args, expected, {'fixture': ['high']}, before)

    def check_plan(self, args, expected, models, before):
        # 保留真实参数解析、队列校验和计划输出，用假清单代替本机查询，拦住工人和额度调用。
        task, rnd = expected['任务'], expected['轮']
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, 'path', sys.path[:]):
            main = runpy.run_path(str(AW))['main']
            from frclyo import dispatch
            with mock.patch.object(dispatch.models, 'dispatch_catalog', return_value=models) as catalog, \
                    mock.patch.object(dispatch, 'read_quota') as quota, \
                    mock.patch.object(dispatch, 'dispatch') as schedule, \
                    mock.patch.object(dispatch.subprocess, 'Popen') as start, contextlib.redirect_stdout(output):
                self.assertEqual(main(args), 0)
                catalog.assert_called_once()
                schedule.assert_not_called()
                start.assert_not_called()
                quota.assert_not_called()
        summary, plan = output.getvalue().splitlines()
        self.assertIn('试跑：1 件，并行 1', summary)
        self.assertEqual(json.loads(plan), dict(expected, 网页=0, 命令网络=0, 子agent=0))
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse((self.data / '交付' / task / rnd).exists())
        self.assertFalse((self.data / '运行时/派活').exists())

    def opencode_block(self, block):
        # 从改写说明取出带双引号的完整参数，绝不由测试代补引号或去掉冒号。
        page = (ROOT / GUIDE).read_text(encoding='utf-8')
        note = page.split('## 确认后再正式派活', 1)[0].split('若改用 OpenCode', 1)[1]
        self.assertIn("`LEVEL=''`", note)
        argument = re.search(r'`("\$\{LEVEL:?\?[\u4e00-\u9fff]+\}")`', note)
        self.assertIsNotNone(argument, '改写说明须给出带双引号的 LEVEL 参数')
        for old, new in [('"${LEVEL:?请设置档位}"', argument.group(1)),
                         ('"工人": "codex"', '"工人": "opencode"'), ('"档位": level', '"变体": level')]:
            self.assertIn(f'`{new}`', note)
            self.assertEqual(block.count(old), 1)
            block = block.replace(old, new)
        return block

    def test_opencode_default_and_named_variants_dry_run(self):
        # 同一张卡分别写新队列。原示例恰好解包七个参数，空值丢失或多传都会失败。
        _, paths, card, copy, queue = self.steps()
        block = self.opencode_block(queue)
        before = self.ledger.read_bytes()
        prepared = self.example(paths, card, copy)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        for level in ('', 'high'):
            with self.subTest(level=level):
                target = self.cards / f"{TASK}-r1.{level or 'default'}.queue.json"
                result = self.example(paths, f'QUEUE="$WORK/任务卡/{target.name}"', 'MODEL=a/m',
                                      f"LEVEL='{level}'", block)
                self.assertEqual(result.returncode, 0, result.stderr)
                args = result.stdout.splitlines()
                self.assertEqual(args, ['派活', str(target), '--并行', '1', '--试跑'])
                expected = dict(任务=TASK, 轮='r1', 卡=str(self.cards / f'{TASK}-r1.txt'),
                                输入=str(self.data / '素材' / TASK / 'r1'), 工人='opencode',
                                模型='a/m', 变体=level, 超时=3600, 快速档=0)
                self.assertEqual(json.loads(target.read_text(encoding='utf-8')), [expected])
                # 原队列只写变体，预检才补入同值档位和默认步数。
                plan = dict(expected, 档位=level, 步数=40)
                self.check_plan(args, plan, {'a/m': ['', 'high']}, before)

    def test_missing_variant_and_empty_or_missing_codex_level_stop_before_queue(self):
        # 显式清除夹具自带的 high，未设不能当成默认变体，Codex 还要拒绝空串。
        _, paths, _, _, codex = self.steps()
        opencode = self.opencode_block(codex)
        for block, model, setting, message in [(opencode, 'a/m', 'unset LEVEL', '请设置变体'),
                                               (codex, 'fixture', "LEVEL=''", '请设置档位'),
                                               (codex, 'fixture', 'unset LEVEL', '请设置档位')]:
            with self.subTest(model=model, setting=setting):
                result = self.example(paths, f'MODEL={model}', setting, block)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('LEVEL: ' + message, result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertFalse((self.cards / f'{TASK}-r1.queue.json').exists())

    def test_existing_files_stop_before_edit_copy_or_dry_run(self):
        # 逐个碰撞，确认不会改写已有内容或把旧队列送去试跑。
        _, paths, card, copy, queue = self.steps()
        source = self.data / '素材' / TASK / 'r1'
        source.mkdir(parents=True)
        for block, target in [(card, self.cards / (TASK + '-r1.txt')),
                              (copy, source / '开发集'),
                              (queue, self.cards / (TASK + '-r1.queue.json'))]:
            with self.subTest(target=target):
                target.write_bytes(b'keep')
                result = self.example(paths, block)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('FileExistsError', result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertEqual(target.read_bytes(), b'keep')


if __name__ == '__main__':
    unittest.main(verbosity=2)
