"""当前状态查询与复现提示。账本、脚本和中断都来自临时夹具。"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import ledger, repro
from test_repro_selection import Fixture


class QueryTests(unittest.TestCase):
    header = "任务号\t项目\t状态\t标题\t派活人\t原因/摘要\n"

    def setUp(self):
        # 不加载配置。只读入口只需账本路径。
        tmp = tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve())
        self.addCleanup(tmp.cleanup)
        self.book = Path(tmp.name) / '账本.jsonl'
        paths = mock.patch.object(ledger, 'Paths', return_value=mock.Mock(ledger=self.book))
        self.paths = paths.start()
        self.addCleanup(paths.stop)

    def query(self, *args):
        # 捕获 argparse 的用法错误，区分退出码、表格与人读提示。
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = ledger.main(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def sample(self):
        # 追加顺序与开卡时间故意不同，B 与 C 同秒，D 和 E 从两种终态重开。
        events = [ledger.event('开卡', key, stamp, 项目=project, 标题=key, 来源='AA',
                               派活人='甲', 父任务='') for key, stamp, project in
                  [('A', 3, '甲'), ('B', 1, '甲'), ('C', 1, '甲'), ('D', 5, '甲'),
                   ('E', 4, '乙'), ('F', 2, '甲'), ('G', 6, '乙'), ('H', 7, '甲')]]
        events.extend([
            ledger.event('卡住', 'A', 10, 原因='需材料'),
            ledger.event('备注', 'A', 11, 内容='仍缺'),
            ledger.event('完成', 'B', 12, 结论='未通过', 摘要='需返工'),
            ledger.event('完成', 'C', 13, 结论='通过', 摘要='已交'),
            ledger.event('完成', 'D', 14, 结论='通过', 摘要='旧结论'),
            ledger.event('恢复', 'D', 15, 轮次='r2'),
            ledger.event('放弃', 'E', 16, 原因='暂停'),
            ledger.event('恢复', 'E', 17, 轮次='r3'),
            ledger.event('卡住', 'F', 18, 原因='等待'),
            ledger.event('恢复', 'F', 19),
            ledger.event('完成', 'G', 20, 结论='未通过', 摘要='待补'),
            ledger.event('放弃', 'H', 21, 原因='取消'),
        ])
        self.book.write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf-8')

    def test_current_state_intersection_and_history(self):
        self.sample()
        before = self.book.read_bytes()
        # 逐行与未筛表格对照，既校验状态集合也校验同秒相对次序及展示字段。
        code, out, err = self.query('列表')
        self.assertEqual((code, err), (0, ''))
        lines = {s[0]: s for s in out.splitlines(keepends=True)[1:]}
        self.assertEqual(''.join(lines), 'BCFAEDGH')
        self.assertIn('\t完成（未通过）\t', lines['B'])
        self.assertIn('\t开卡\t', lines['D'])
        self.assertNotIn('旧结论', out)
        for flags, keys in (
                (['--项目', '甲'], 'BCFADH'), (['--在途'], 'FAED'),
                (['--项目', '甲', '--在途'], 'FAD'),
                (['--状态', '开卡'], 'FED'), (['--状态', '放弃'], 'H'),
                (['--状态', '完成'], 'BCG'), (['--项目', '甲', '--状态', '完成'], 'BC'),
                (['--状态', '卡住', '--在途'], 'A'),
                (['--在途', '--状态', '开卡', '--项目', '甲'], 'FD')):
            with self.subTest(flags=flags):
                self.assertEqual(self.query('list', *flags),
                                 (0, self.header + ''.join(lines[k] for k in keys), ''))
        # 重开后列表清除旧结论，查历史仍保留完成与恢复记录。
        code, history, err = self.query('查', 'D')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('[开卡]', history)
        self.assertIn('旧结论', history)
        self.assertIn('恢复  轮次：r2', history)
        self.assertEqual(self.book.read_bytes(), before)
        self.assertEqual(list(self.book.parent.iterdir()), [self.book])

    def test_empty_filtered_and_missing_ledger(self):
        # 缺账本时不创建任何文件，筛选无匹配仍只向 stdout 输出表头。
        self.assertEqual(self.query('list'), (0, self.header, ''))
        for flags in (['--项目', '甲'], ['--在途'], ['--状态', '完成']):
            code, out, err = self.query('列表', *flags)
            self.assertEqual((code, out), (0, self.header))
            self.assertIn('没有符合', err)
        self.assertEqual(list(self.book.parent.iterdir()), [])
        self.sample()
        code, out, err = self.query('列表', '--项目', '乙', '--状态', '放弃')
        self.assertEqual((code, out), (0, self.header))
        self.assertIn('没有符合', err)

    def test_invalid_status_or_combination_before_read(self):
        # 两种顺序同样拒绝，错把动作或结论当作状态时列出全部合法值。
        for flags in (['--状态', '完成', '--在途'], ['--在途', '--状态', '放弃']):
            code, out, err = self.query('列表', *flags)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('--在途', err)
            self.assertIn('--状态', err)
        for invalid in ('恢复', '未通过', '其他', ''):
            code, out, err = self.query('list', '--状态', invalid)
            self.assertEqual((code, out), (2, ''))
            for choice in ('开卡', '卡住', '完成', '放弃'):
                self.assertIn(choice, err)
        self.paths.assert_not_called()


class FeedbackTests(Fixture):
    def test_versions_preserve_rows_summary_and_json(self):
        # 沿用项目的合成子进程与进程表替身，绑定每一行 stdout 及机器字段。
        for option, code, verdict, version in (
                ('输入', 1, '复现', '原版'), ('输入', 0, '没复现', '原版'),
                ('交付', 1, '仍复现', '修复版'), ('交付', 0, '没复现', '修复版')):
            with self.subTest(option=option, code=code):
                before = set(self.results())
                self.script('test_one.py', 'raise SystemExit(%d)' % code)
                status, out, err = self.invoke('--框架', option)
                self.assertEqual(status, 0)
                result, = set(self.results()) - before
                row, = json.loads(result.read_text())
                self.assertEqual(list(row), ['test', 'exit_code', 'verdict', 'first_failure', 'attempts'])
                self.assertEqual((row['verdict'], row['exit_code'], row['first_failure']), (verdict, code, ''))
                self.assertEqual(list(row['attempts'][0]),
                                 ['cwd', 'log', 'exit_code', 'timed_out', 'launch_error', 'cleanup_error'])
                metadata = json.loads((result.parent / 'run.json').read_text())
                self.assertEqual(list(metadata), ['framework', 'framework_source', 'framework_copy',
                                                  'sandbox', 'reviewed_tests', 'expectation'])
                label, positive = (('原版复现核对', '复现') if option == '输入'
                                   else ('修复版应全部没复现', '仍复现'))
                self.assertEqual(out, '框架：%s（%s）\n日志：%s\n"test_one.py"\texit=%d\t%s\t—\n'
                                 '汇总（%s）：%s %d；没复现 %d；测试本身出错 0；环境受限 0\n' %
                                 (self.run / option / '框架', version, result.parent, code, verdict,
                                  label, positive, code, 1 - code))
                for piece in (version, '1 项' + verdict, '收集完成不等于通过'):
                    self.assertIn(piece, err)

    def test_skips_no_tests_and_missing_dependency_do_not_reclassify(self):
        # 故意先打印普通失败，再给出多个未完成信号。stderr 不转印模块名或任意内容。
        self.script('test_skip.py', '''print("FAIL: first")
print("Ran 0 tests in 0.001s")
print("OK (skipped=3)")
print("ModuleNotFoundError: No module named 'synthetic_private_name'")
print("KeyboardInterrupt")
raise SystemExit(1)
''')
        status, out, err = self.invoke('--框架', '交付')
        self.assertEqual(status, 0)
        self.assertIn('exit=1\t仍复现\tFAIL: first', out)
        for piece in ('跳过', '未跑', '中断', '缺少依赖', '待核实', '仍复现'):
            self.assertIn(piece, err)
        self.assertNotIn('synthetic_private_name', err)
        self.assertEqual(len(self.launches), 1)
        # 后一次调用不得继承前一轮的提示，也不能从普通异常猜测缺依赖。
        self.script('test_skip.py', 'print("ImportError: bad format")\n')
        status, out, err = self.invoke()
        self.assertEqual(status, 0)
        self.assertIn('exit=0\t没复现', out)
        self.assertNotIn('依赖', err)
        self.assertNotIn('跳过', err)
        self.assertIn('待核实', err)

    def test_mixed_results_and_environment(self):
        # 权限诊断按原规则优先，正常项、异常项和环境受限项全部保留。
        self.script('test_a.py', 'print("PermissionError: fixture")')
        self.script('test_b.py', 'raise SystemExit(1)')
        self.script('test_c.py', 'raise SystemExit(2)')
        self.script('test_d.py', 'pass')
        code, out, err = self.invoke('--框架', '交付')
        self.assertEqual(code, 1)
        self.assertIn('仍复现 1；没复现 1；测试本身出错 1；环境受限 1', out)
        for piece in ('仍复现', '没复现', '测试本身出错', '环境受限', '待核实'):
            self.assertIn(piece, err)
        self.assertNotIn('依赖', err)

    def test_all_skipped_and_partial_skip_are_distinct(self):
        # 相邻计数相等也可能有子测试通过，只能提醒核实是否全跳过。
        for skipped in (2, 1):
            self.script('test_group.py', "print('Ran 2 tests in 0.001s\\n\\nOK (skipped=%d)')" % skipped)
            code, out, err = self.invoke('--框架', '交付')
            self.assertEqual(code, 0)
            self.assertIn('exit=0\t没复现', out)
            self.assertIn('跳过', err)
            self.assertEqual('是否全跳过待核实' in err, skipped == 2)
            self.assertNotIn('全部跳过', err)
            self.assertIn('覆盖不足', err)
            self.assertIn('待核实', err)
            self.assertNotIn('请对照原版', err)
            self.assertNotIn('依赖', err)

    def test_nested_sandbox_and_dependency_preserve_both_signals(self):
        # 同时有嵌套失败和缺模块时，原环境分类和不重试约定保持不变。
        self.script('test_nested.py', '''print("sandbox-exec: sandbox_apply: Operation not permitted")
print("ModuleNotFoundError: No module named 'frclyo'")
raise SystemExit(2)
''')
        code, out, err = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.launches), 1)
        self.assertIn('环境受限：沙箱不能嵌套', out)
        for piece in ('环境受限', '缺少依赖', '待核实'):
            self.assertIn(piece, err)
        self.assertNotIn('--不套沙箱', err)

    def test_long_line_and_later_diagnostics(self):
        # 无法完整解读长行时保留不确定性，继续处理后续行，不回显原始内容。
        self.script('test_long.py', '''print("x" * 100000 + "fixture-end")
print("SKIP: fixture-only")
print("FileNotFoundError: fixture-only")
''')
        code, out, err = self.invoke('--框架', '交付')
        self.assertEqual(code, 0)
        self.assertIn('exit=0\t没复现', out)
        for piece in ('长行', '跳过', '待核实'):
            self.assertIn(piece, err)
        self.assertNotIn('fixture', err)
        self.assertNotIn('依赖', err)
        self.assertLess(len(err), 150)

    def collect(self, attempts):
        # 在启动边界注入结果。保留真实的选取、日志读取、结果写入与异常传播。
        self.out, self.err = io.StringIO(), io.StringIO()
        with mock.patch.object(repro.sys, 'platform', 'darwin'), \
                mock.patch.object(repro, 'SANDBOX', __file__), \
                mock.patch.object(repro, 'attempt', side_effect=attempts), \
                mock.patch.object(repro.subprocess, 'Popen', side_effect=AssertionError('不应启动')), \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return repro.main(['TEST-repro', 'r1', '--框架', '交付'])

    def collect_success(self, *records):
        # 只替换尝试的退出码和日志；用落盘记录核对次数、顺序和最后一次判定。
        self.script('test_hints.py', 'pass')
        before = set(self.results())
        pending = iter(records)

        def record(test, cwd, env, profile, log, seconds):
            code, text = next(pending)
            log.write_text(text, encoding='utf-8')
            return dict(cwd=str(cwd), log=log.name, exit_code=code, timed_out=False,
                        launch_error='', cleanup_error='')

        self.assertEqual(self.collect(record), 0)
        result, = set(self.results()) - before
        row, = json.loads(result.read_text())
        self.assertEqual([a['exit_code'] for a in row['attempts']], [code for code, _ in records])
        self.assertEqual((row['exit_code'], row['verdict'], row['first_failure']), (0, '没复现', ''))
        self.assertIn('exit=0\t没复现\t—', self.out.getvalue())
        return self.err.getvalue()

    def check_skips(self, cases, runs, skips, verbosity=2):
        # 用标准库生成详细行或纯汇总，先核实真实计数，再走复测入口。
        log = io.StringIO()
        result = unittest.TextTestRunner(stream=log, verbosity=verbosity).run(unittest.TestSuite(cases))
        self.assertTrue(result.wasSuccessful(), log.getvalue())
        self.assertEqual((result.testsRun, len(result.skipped)), (runs, skips))
        err = self.collect_success((0, log.getvalue()))
        for piece in ('有测试跳过', '覆盖不足', '结论待核实', '收集完成不等于通过'):
            self.assertIn(piece, err)
        self.assertNotRegex(err, '全部跳过|全组跳过|整组未跑|全部未跑|请对照原版')
        return err

    def test_method_skips_without_subtests(self):
        # 跳过装饰器和方法内跳过都会计数，纯汇总不足以证明是否全跳过。
        class Methods(unittest.TestCase):
            @unittest.skip('合成条件')
            def test_disabled(self):
                self.fail()

            def test_optional(self):
                self.skipTest('可选条件')

        for detail in (0, 2):
            with self.subTest(detail=detail):
                err = self.check_skips([Methods('test_disabled'), Methods('test_optional')], 2, 2, detail)
                self.assertIn('是否全跳过待核实', err)
                self.assertNotIn('依赖', err)

    def test_partial_subtests_with_equal_counts(self):
        # 一个普通方法和一个子测试均实际通过，另两个子测试分别记为跳过。
        executed = []

        class Matrix(unittest.TestCase):
            def test_ok(self):
                executed.append('方法')

            def test_matrix(self):
                for value in range(3):
                    with self.subTest(value=value):
                        if value:
                            self.skipTest('可选条件')
                        executed.append('子测试')

        for detail in (0, 2):
            with self.subTest(detail=detail):
                executed.clear()
                err = self.check_skips([Matrix('test_ok'), Matrix('test_matrix')], 2, 2, detail)
                self.assertEqual(executed, ['方法', '子测试'])
                self.assertNotIn('未跑', err)

    def test_class_setup_skip_alone_and_with_success(self):
        # 类初始化跳过不增加方法数；另一个类跑成功时也可能出现两个相同的计数。
        class Unavailable(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("No module named 'fixture_class'")

            def test_unused(self):
                self.fail()

        err = self.check_skips([Unavailable('test_unused')], 0, 1)
        self.assertIn('有测试未跑', err)
        self.assertIn('缺少依赖', err)
        self.assertNotIn('fixture_class', err)
        ran = []
        other = unittest.FunctionTestCase(lambda: ran.append(True))
        err = self.check_skips([Unavailable('test_unused'), other], 1, 1)
        self.assertEqual(ran, [True])
        self.assertNotIn('未跑', err)

    def test_quoted_skip_dependency_and_noise(self):
        # 由 unittest 选择外层引号。普通导入异常、文件缺失和提及报错的说明均无缺模块证据。
        class Optional(unittest.TestCase):
            def runTest(self):
                self.skipTest(reason)

        for reason, missing in (
                (str(ModuleNotFoundError("No module named 'fixture_pkg.sub'")), True),
                ('No module named "fixture_mod"', True),
                ('ImportError: bad format', False),
                ('FileNotFoundError: fixture_file', False),
                ("示例 No module named 'fixture_mod'", False),
                ("No module named 'fixture_mod' 已解决", False),
                ("No module named 'fixture_mod", False),
                ("No module named 'fixture..mod'", False)):
            with self.subTest(reason=reason):
                err = self.check_skips([Optional()], 1, 1)
                if missing:
                    self.assertIn('缺少依赖', err)
                else:
                    self.assertNotIn('依赖', err)
                self.assertNotIn('fixture', err)
                self.assertNotIn(reason, err)

    def test_skip_reason_must_be_complete(self):
        # 恰在截断点闭合的引号、无外层引号和普通说明都不能单独证明缺模块。
        suffix = ' ... skipped %r' % "No module named 'fixture_cut'"
        exact = suffix.rjust(1024, 'x')
        self.assertIn('缺少依赖', self.collect_success((0, exact)))
        err = self.collect_success((0, exact + ' 示例\n'
                                    "test_x ... skipped No module named 'fixture_raw'\n"
                                    "提示 No module named 'fixture_text'\n"))
        for piece in ('长行', '跳过', '待核实'):
            self.assertIn(piece, err)
        self.assertNotRegex(err, '依赖|fixture')

    def test_interrupted_and_ordinary_attempts_before_successful_retry(self):
        # 只注入退出值，不发送信号。缺框架导致的普通重试不能被误报为中断。
        first = "ModuleNotFoundError: No module named 'frclyo.fixture_private'\n"
        for code in (-2, -15, -1, 130, 143, 129, 2):
            with self.subTest(code=code):
                err = self.collect_success((code, first), (0, 'fixture_retry_ok\n'))
                self.assertEqual('先前尝试可能被中断' in err, code != 2)
                self.assertEqual('中断' in err, code != 2)
                self.assertNotRegex(err, '收集中断|失败|未跑|fixture|frclyo|ModuleNotFoundError')
                for piece in ('缺少依赖', '1 项没复现', '结论待核实', '收集完成不等于通过'):
                    self.assertIn(piece, err)

    def test_no_matching_tests(self):
        # 准备失败不能声称执行过或没复现。
        self.assertEqual(self.collect([]), 1)
        self.assertEqual(self.out.getvalue(), '')
        for piece in ('没有找到匹配', '未跑', '待核实'):
            self.assertIn(piece, self.err.getvalue())
        self.assertEqual(self.results(), [])

    def test_all_launches_failed(self):
        # 启动失败仍有结果行，但没有任何成功启动的测试。
        def failed(test, cwd, env, profile, log, seconds):
            log.write_bytes(b'')
            return dict(log=log.name, cwd=str(cwd), launch_error='无法启动', exit_code=None,
                        timed_out=False, cleanup_error='')
        for name in ('test_a.py', 'test_b.py'):
            self.script(name, 'pass')
        self.assertEqual(self.collect(failed), 1)
        self.assertIn('测试本身出错 2', self.out.getvalue())
        for piece in ('启动失败', '全部未跑', '待核实'):
            self.assertIn(piece, self.err.getvalue())
        self.assertNotIn('依赖', self.err.getvalue())

    def test_retry_failing_to_launch_does_not_erase_first_attempt(self):
        # 非协议退出触发一次兼容重试。第二次无法启动不抹掉第一次的线索。
        def retry(test, cwd, env, profile, log, seconds):
            second = cwd.name == '交付'
            log.write_bytes(b'' if second else b"ModuleNotFoundError: No module named 'frclyo'\n")
            return dict(log=log.name, cwd=str(cwd), launch_error='无法启动' if second else '',
                        exit_code=None if second else 2, timed_out=False, cleanup_error='')
        self.script('test_retry.py', 'pass')
        self.assertEqual(self.collect(retry), 1)
        self.assertEqual(len(json.loads(self.results()[0].read_text())[0]['attempts']), 2)
        self.assertNotIn('全部未跑', self.err.getvalue())
        self.assertIn('重试启动失败', self.err.getvalue())
        self.assertIn('缺少依赖', self.err.getvalue())

    def test_multiple_signals_one_read_and_partial_interruption(self):
        # 先完成一项，再模拟中断。未完成项没有结果行，保留所有并存的线索。
        for name in ('test_a.py', 'test_b.py', 'test_c.py'):
            self.script(name, 'pass')
        original = Path.open
        reads = []

        def opened(path, mode='r', *args, **kwargs):
            if path.suffix == '.log' and 'r' in mode:
                reads.append(path.name)
            return original(path, mode, *args, **kwargs)

        def interrupted(test, cwd, env, profile, log, seconds):
            if test.name == 'test_b.py':
                raise KeyboardInterrupt
            log.write_bytes(b'PermissionError: synthetic\nOK (skipped=2)\n')
            return dict(log=log.name, cwd=str(cwd), launch_error='', exit_code=-15,
                        timed_out=True, cleanup_error='未确认收尾')

        with mock.patch.object(Path, 'open', opened), self.assertRaises(KeyboardInterrupt):
            self.collect(interrupted)
        self.assertEqual(reads, ['test_a.py.attempt-1.log'])
        self.assertEqual([r['test'] for r in json.loads(self.results()[0].read_text())], ['test_a.py'])
        self.assertNotIn('汇总', self.out.getvalue())
        for piece in ('超时', '收尾', '访问被拒绝', '跳过', '收集中断', '1/3', '当前项未完成',
                      '后续 1 项未跑', '待核实'):
            self.assertIn(piece, self.err.getvalue())

    def test_termination_before_first_result(self):
        # SIGTERM 转换出的退出码继续向上传播，不能把当前项推断为已跑完。
        self.script('test_a.py', 'pass')
        self.script('test_b.py', 'pass')
        with self.assertRaises(SystemExit) as caught:
            self.collect(SystemExit(143))
        self.assertEqual(caught.exception.code, 143)
        self.assertEqual(self.results(), [])
        self.assertIn('0/2', self.err.getvalue())
        self.assertIn('后续 1 项未跑', self.err.getvalue())

    def test_io_error_after_one_result(self):
        # 读写故障保留原退出 1 及原诊断，不能根据剩余文件重建或编造结果。
        def fail_second(test, cwd, env, profile, log, seconds):
            if test.name == 'test_b.py':
                raise OSError('合成故障')
            log.write_bytes(b'')
            return dict(log=log.name, cwd=str(cwd), launch_error='', exit_code=1,
                        timed_out=False, cleanup_error='')
        for name in ('test_a.py', 'test_b.py', 'test_c.py'):
            self.script(name, 'pass')
        self.assertEqual(self.collect(fail_second), 1)
        self.assertEqual(len(json.loads(self.results()[0].read_text())), 1)
        for piece in ('1 项仍复现', '1/3', '当前项未完成', '后续 1 项未跑', '复现未完成：', '待核实'):
            self.assertIn(piece, self.err.getvalue())
        self.assertNotIn('全部未跑', self.err.getvalue())


if __name__ == '__main__':
    unittest.main()
