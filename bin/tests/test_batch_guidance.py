"""终端引导离线回归。只用临时数据、假时钟和假进程，不调用真实工人或额度服务。"""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import dispatch, execution, ledger


class Terminal(io.StringIO):
    """独立切换两条流的终端属性，保留完整输出用于逐字断言。"""
    def isatty(self):
        return True


class BatchTests(unittest.TestCase):
    def setUp(self):
        # 使用本例的卡、空输入与账本，保留真实路径校验、登记和批次文件写入。
        temporary = tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root / '运行时/派活'
        self.ledger = self.root / '账本.jsonl'
        self.cfg = dict(work_dir=str(self.root), ledger_file=str(self.ledger),
                        deliver_dir=str(self.root / '交付'))
        (self.root / '卡').write_text('测试')
        (self.root / '输入').mkdir()
        self.tick = 0
        self.quota = mock.Mock(return_value={'已用': 5})
        self.launch = mock.Mock(side_effect=self.process)
        self.receipt = mock.Mock(return_value={'状态': '执行完成', '退出码': 0})

    def job(self, task, worker='codex'):
        # 每个任务只开一次卡，跨轮使用同一份显式指定的测试输入。
        with self.ledger.open('a') as stream:
            stream.write(json.dumps(ledger.event('开卡', task, 标题='测试', 项目='测试',
                                                  来源='测试', 派活人='测试', 父任务='')) + '\n')
        return dict(任务=task, 工人=worker, 模型='family/model' if worker == 'opencode' else 'model',
                    档位='high', 超时=10, 卡='卡', 输入='输入')

    def sleep(self, seconds):
        # 只推进调度时钟，轮询次数设上界，防止假进程夹具出错后死等。
        self.assertEqual(seconds, 0.05)
        self.tick += 1
        self.assertLess(self.tick, 1000)

    def process(self, cmd, **kwargs):
        # 每个脚本在一百次调度后结束，轮询本身不推进时间。
        deadline = self.tick + 100
        return mock.Mock(poll=lambda: 0 if self.tick >= deadline else None)

    def invoke(self, jobs, *args, stderr=Terminal, stdout=io.StringIO):
        # 不经过真实配置、模型查询、脚本或回执；两条输出流互不借用终端属性。
        queue = self.root / 'queue.json'
        queue.write_text(json.dumps(jobs))
        clock = mock.Mock(monotonic=lambda: self.tick * 0.05, sleep=self.sleep)
        out, err = stdout(), stderr()
        with mock.patch.object(dispatch.config, 'load', return_value=self.cfg), \
                mock.patch.object(dispatch.models, 'dispatch_catalog',
                                  return_value={'model': ['high'], 'family/model': ['high']}), \
                mock.patch.object(dispatch, 'time', clock), \
                mock.patch.object(dispatch, 'read_quota', self.quota), \
                mock.patch.object(dispatch, 'read_receipt', self.receipt), \
                mock.patch.object(dispatch.subprocess, 'Popen', self.launch), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = dispatch.main([str(queue), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        self.rows = [json.loads(line) for path in self.output.glob('*.jsonl')
                     for line in path.read_text().splitlines()]
        return rc

    def snapshots(self, total):
        # 核对每一帧，六个互斥状态之和都要等于总件数，连续相同状态不可刷屏。
        lines = [line for line in self.err.splitlines() if line.startswith('批次进度')]
        self.assertTrue(lines)
        self.assertNotIn('批次进度', self.out)
        states = []
        for i, line in enumerate(lines):
            match = re.match(r'批次进度（共 (\d+) 项）排队 (\d+) \| 脚本运行中 (\d+) \| '
                             r'完成 (\d+) \| 失败 (\d+) \| 额度跳过 (\d+) \| 被中断 (\d+)', line)
            self.assertIsNotNone(match, line)
            size, *counts = map(int, match.groups())
            self.assertEqual((size, sum(counts)), (total, total), line)
            if i:
                self.assertNotEqual(line, lines[i - 1])
            states.append(counts)
        return states

    def test_duplicate_positions_default_and_explicit_round(self):
        # 不合法项也占原序号；第三次重复仍指向首次。正式校验失败不查额度、不记备注。
        job = self.job('T')
        before = self.ledger.read_bytes()
        self.assertEqual(self.invoke([None, job, dict(job, 轮='r2'), dict(job, 轮='r1'), job]), 2)
        duplicates = [line for line in self.err.splitlines() if '同一任务/轮重复' in line]
        self.assertEqual(len(duplicates), 2)
        for number, line in zip((4, 5), duplicates):
            for item in ('第 2 项', '第 %d 项' % number, '任务 T', '轮次 r1'):
                self.assertIn(item, line)
        self.assertIn('第 1 项：必须是对象', self.err)
        self.assertNotIn('批次进度', self.err)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse(self.rows)
        self.launch.assert_not_called()
        self.quota.assert_not_called()

    def test_cross_round_and_redirected_validation(self):
        # 重定向保留旧诊断和试跑输出，跨轮可以分别启动。
        job = self.job('T')
        self.assertEqual(self.invoke([job, job], '--试跑', stderr=io.StringIO, stdout=Terminal), 2)
        self.assertEqual(self.err, '整批未启动：\n第 2 项：同一任务/轮重复\n')
        jobs = [job, dict(job, 轮='r2')]
        self.assertEqual(self.invoke(jobs, '--试跑'), 0)
        self.assertEqual(self.err, '')
        self.assertEqual([json.loads(line)['轮'] for line in self.out.splitlines()[1:]], ['r1', 'r2'])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.invoke(jobs), 0)
        self.assertEqual([row['轮'] for row in self.rows], ['r1', 'r2'])
        self.assertEqual(self.launch.call_count, 2)

    def test_existing_round_and_invalid_path_are_distinct(self):
        # 既有交付须保留，普通路径错误不能被解释为占用。
        job = self.job('T')
        run = self.root / '交付/T/r1'
        run.mkdir(parents=True)
        (run / '原件').write_bytes(b'keep')
        self.assertEqual(self.invoke([job], '--试跑'), 2)
        for item in ('轮次路径已存在（包括文件或断链）', '核实原轮', 'T/r1'):
            self.assertIn(item, self.err)
        self.assertEqual((run / '原件').read_bytes(), b'keep')
        with mock.patch.object(dispatch, 'validate_run', side_effect=ValueError('不应外显')):
            self.assertEqual(self.invoke([job], '--试跑'), 2)
        self.assertEqual(self.err, '整批未启动：\n第 1 项：轮次路径不是交付下的真实目录路径\n')
        self.launch.assert_not_called()

    def test_round_taken_between_validation_and_note(self):
        # 在查额度时创建原轮，真实登记检查应拒绝它，保持既有 JSONL 错误分类。
        job = self.job('T')
        def occupy(cfg):
            (self.root / '交付/T/r1').mkdir(parents=True)
            return {'已用': 1}
        self.quota.side_effect = occupy
        self.assertEqual(self.invoke([job]), 1)
        for item in ('T/r1', '轮次在校验后被占用', '核实原轮'):
            self.assertIn(item, self.err)
        self.assertEqual(self.rows[0]['错误'], '启动失败（FileExistsError）')
        self.assertIsNone(self.rows[0]['退出码'])
        self.assertEqual(len(ledger.read_events(self.ledger)), 1)
        self.launch.assert_not_called()
        self.assertEqual(self.snapshots(1)[-1], [0, 0, 0, 1, 0, 0])

    def test_note_then_failed_spawn_is_never_running(self):
        # 即使异常类型相同、已有派出备注，创建进程失败也不算执行、不重派。
        self.launch.side_effect = FileExistsError('轮次在校验后被占用')
        self.assertEqual(self.invoke([self.job('T')]), 1)
        self.assertEqual(ledger.read_events(self.ledger)[-1]['动作'], '备注')
        self.assertIn('启动失败', self.err)
        self.assertNotIn('占用', self.err)
        self.assertEqual(self.snapshots(1), [[1, 0, 0, 0, 0, 0], [0, 0, 0, 1, 0, 0]])
        self.assertEqual(self.launch.call_count, 1)
        self.receipt.assert_not_called()

    def test_wait_reasons_require_observed_branch_and_no_poll_spam(self):
        # 并行槽尚有剩余时才能观察到同家/同账号等待，满槽后不猜后续同家状态。
        jobs = [self.job('A', 'opencode'), self.job('B', 'opencode'),
                self.job('C', 'agy'), self.job('D', 'agy'), self.job('E'), self.job('F', 'opencode')]
        self.assertEqual(self.invoke(jobs, '--并行', '3'), 0)
        self.assertEqual(self.tick, 300)
        self.assertEqual(self.snapshots(6), [[6, 0, 0, 0, 0, 0], [3, 3, 0, 0, 0, 0],
                                            [1, 2, 3, 0, 0, 0], [0, 1, 5, 0, 0, 0], [0, 0, 6, 0, 0, 0]])
        first = self.err.splitlines()[1]
        for reason in ('B/r1 等待（本批 OpenCode 同家串行）', 'D/r1 等待（本批 agy 串行）',
                       'F/r1 等待（并行槽已满）'):
            self.assertIn(reason, first)
        self.assertNotIn('提供方锁忙', self.err)
        self.assertNotIn('等待', self.err.splitlines()[-1])

    def test_busy_lock_then_lock_error_no_false_start(self):
        # 只有锁返回忙才提示等待，锁错误进入原失败分支，不能推断持锁方。
        with mock.patch.object(dispatch, 'provider_lock', side_effect=[None] * 60 + [ValueError('内部')]):
            self.assertEqual(self.invoke([self.job('A', 'opencode')]), 1)
        self.assertEqual(self.err.count('提供方锁忙'), 1)
        self.assertNotIn('其他批次', self.err)
        self.assertNotIn('内部', self.err)
        self.assertEqual(self.rows[0]['错误'], '提供方锁不可用（ValueError）')
        self.assertEqual(len(self.snapshots(1)), 3)
        self.launch.assert_not_called()

    def test_quota_and_bad_receipt_are_terminal_states(self):
        # 额度未知、额度触顶、锁存跳过、回执不可用各只结算一次。
        self.quota.side_effect = [{'错误': '内部'}, {'已用': 95}]
        self.receipt.side_effect = ValueError('内部')
        jobs = [self.job('A'), self.job('B'), self.job('C'), self.job('D', 'agy')]
        self.assertEqual(self.invoke(jobs), 1)
        self.assertEqual(self.snapshots(4)[-1], [0, 0, 0, 2, 2, 0])
        self.assertEqual([row['状态'] for row in self.rows], ['失败', '额度跳过', '额度跳过', '失败'])
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.quota.call_count, 2)
        self.assertNotIn('内部', self.err)

    def test_stop_after_launch_drains_without_stale_wait(self):
        # 就地调用派活已登记的处理器，不给真实进程发信号。
        original = self.sleep
        def stop(seconds):
            if self.tick == 1:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            original(seconds)
        self.sleep = stop
        self.assertEqual(self.invoke([self.job('A'), self.job('B')], '--并行', '1'), 130)
        self.assertEqual(self.snapshots(2)[-2:], [[0, 1, 0, 0, 0, 1], [0, 0, 1, 0, 0, 1]])
        self.assertIn('已停派，等待已启动的脚本结束', self.err)
        self.assertEqual(self.err.count('并行槽已满'), 1)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual([row['状态'] for row in self.rows], ['被中断', '完成'])

    def test_stop_after_note_never_counts_a_running_process(self):
        # 精确停在登记与创建进程之间，备注存在也只能算被中断。
        note = dispatch.note_start
        def stop(*args):
            note(*args)
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        with mock.patch.object(dispatch, 'note_start', side_effect=stop):
            self.assertEqual(self.invoke([self.job('T')]), 130)
        self.launch.assert_not_called()
        self.assertEqual(ledger.read_events(self.ledger)[-1]['动作'], '备注')
        self.assertEqual(self.snapshots(1), [[1, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 1]])

    def test_disconnected_progress_stream_does_not_change_result(self):
        # 给新增提示注入输出故障，调度仍需结算，不能因为打印失败多启动一次。
        class Disconnected(Terminal):
            def write(self, data):
                raise BrokenPipeError()
        self.assertEqual(self.invoke([self.job('T')], stderr=Disconnected), 0)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual([row['状态'] for row in self.rows], ['完成'])

    def test_redirected_stderr_keeps_exact_table_and_fields(self):
        # stdout 即使是终端，也不能使重定向的 stderr 获得任何进度。
        self.assertEqual(self.invoke([self.job('A')], stderr=io.StringIO, stdout=Terminal), 0)
        self.assertEqual(self.err, '')
        row, = self.rows
        batch = row['批次']
        self.assertEqual(self.out, '批次记录：%s\n\n批次 %s\n任务\t轮\t工人\t状态\t退出码\t用时秒\ttoken\n'
                         'A\tr1\tcodex\t完成\t0\t5.0\t0\n完成 1 | 失败 0 | 额度跳过 0 | 被中断 0 | token 合计 0\n'
                         % (self.output / (batch + '.jsonl'), batch))
        self.assertEqual(set(row), set('任务 轮 工人 模型 档位 状态 退出码 用时秒 回执状态 用量 额度前 额度后 批次 批次被中断'.split()))
        info = json.loads((self.output / (batch + '.批次.json')).read_text())
        self.assertEqual(set(info), set('批次号 开始时间 总件数 并行数 额度上限 任务 结束时间 结束状态'.split()))


class SummaryTests(unittest.TestCase):
    def setUp(self):
        # 两个独立目录分别模拟公开交付与宿主控制目录。
        temporary = tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve())
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.control, self.run = root / '控制 目录', root / '交付/T/r3'
        self.control.mkdir()
        self.run.mkdir(parents=True)
        self.private, self.public = self.control / 'receipt.json', self.run / '回执.json'
        self.receipt = dict(项目='项\n目', 任务编号='T', 轮次编号='r3', 状态='失败', 错误=['内部诊断'])

    def summary(self, receipt=None, stream=Terminal):
        # 摘要不能多读结果、日志或公开回执，也不应把原始错误写到任一条流。
        with contextlib.redirect_stdout(stream()) as out, contextlib.redirect_stderr(Terminal()) as err, \
                mock.patch.object(execution, 'safe_read', wraps=execution.safe_read) as read:
            execution.receipt_summary(self.control, self.run, receipt)
        if receipt is None:
            read.assert_called_once_with(self.private)
        else:
            read.assert_not_called()
        self.assertEqual(err.getvalue(), '')
        self.assertNotIn('内部诊断', out.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        return out.getvalue()

    def test_reaping_requires_boolean_true_and_pipes_stay_exact(self):
        # 严格区分真假、缺失和坏类型，包括在 Python 中与 True 相等的整数 1。
        for status in ('失败', '超时'):
            for value in (True, False, None, 1, 'true', [], {}):
                with self.subTest(status=status, value=value):
                    receipt = dict(self.receipt, 状态=status)
                    if value is not None:
                        receipt['进程组已回收'] = value
                    line = self.summary(receipt)
                    self.assertIn('核对原轮', line)
                    if value is True:
                        self.assertIn('部分成果', line)
                        self.assertNotIn('暂勿重派', line)
                    else:
                        self.assertIn('暂勿重派', line)
                        self.assertNotIn('进程组已回收', line)
                    self.assertEqual(self.summary(receipt, io.StringIO),
                                     '【项目 项目】T r3 %s（回执：%s）\n' % (status, self.public))

    def test_publish_failure_uses_real_host_receipt_only_on_terminal(self):
        # 用同名目录触发真实发布失败；未回收路径不观察模型、不读取工人结果。
        self.public.mkdir()
        execution.write_json(self.control / 'status.json',
                             dict(rc=124, timed_out=True, group_reaped=False, errors=['内部诊断']))
        with contextlib.redirect_stderr(io.StringIO()) as diagnostic:
            rc = execution.finalize('codex', self.run, self.control, 'T', 'r3',
                                    'model', 'high', 'start', 'end', 'sha')
        self.assertEqual(rc, 124)
        self.assertTrue(self.private.is_file())
        self.assertIn('回执发布失败', diagnostic.getvalue())
        before = self.private.read_bytes()
        line = self.summary()
        self.assertIn('宿主回执', line)
        self.assertIn(str(self.private), line)
        self.assertNotIn(str(self.public), line)
        self.assertNotIn(json.loads(before)['错误'][-1], line)
        self.assertIn('暂勿重派', line)
        self.assertEqual(self.summary(stream=io.StringIO), '【项目 】T r3 超时（回执：%s）\n' % self.public)
        self.assertEqual(self.private.read_bytes(), before)

    def test_failed_publication_after_reaping_keeps_partial_work_hint(self):
        # 失败和超时独立于回收状态，发布失败不能盖掉先查部分成果的引导。
        execution.write_json(self.private, dict(self.receipt, 进程组已回收=True,
                                                错误=['内部诊断', '回执发布失败：内部诊断']))
        line = self.summary()
        self.assertIn(str(self.private), line)
        self.assertNotIn(str(self.public), line)
        self.assertIn('部分成果', line)
        self.assertEqual(self.summary(stream=io.StringIO), '【项目 项目】T r3 失败（回执：%s）\n' % self.public)

    def test_no_path_guess_from_raw_text_or_injected_receipt(self):
        # 公开文件缺失、错误中夹带相同字样、异常字段类型和直接传入回执都不足以改路径。
        marker = '回执发布失败：内部诊断'
        for errors in ([42], ['内部诊断：' + marker], [marker, '其他'], marker, None):
            execution.write_json(self.private, dict(self.receipt, 错误=errors))
            self.assertIn(str(self.public), self.summary())
        self.assertIn(str(self.public), self.summary(dict(self.receipt, 错误=[marker])))
        for status in ('执行完成', '准备失败'):
            receipt = dict(self.receipt, 状态=status)
            for stream in (Terminal, io.StringIO):
                self.assertEqual(self.summary(receipt, stream),
                                 '【项目 项目】T r3 %s（回执：%s）\n' % (status, self.public))


if __name__ == '__main__':
    unittest.main()
