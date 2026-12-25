"""B166：真实匿名管道与合成脚本；不运行内核沙箱或查询宿主进程表。"""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import repro
from test_repro_selection import Fixture


class OutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.log = self.work / 'output.log'
        self.script = self.work / 'test_output.py'

    def run_script(self, body, seconds=5, cleanup=None):
        self.script.write_text(body)
        def reap(process):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            return True
        with mock.patch.object(repro.execution, 'Descendants'), \
                mock.patch.object(repro, 'stop_group', side_effect=cleanup or reap):
            return repro.attempt(self.script, self.work, dict(os.environ), None,
                                 self.log, seconds)

    def test_large_binary_stdout_stderr_are_exact_and_child_has_only_pipe(self):
        payload = bytes(range(256)) * 8192
        result = self.run_script('import os, stat\n'
            'assert stat.S_ISFIFO(os.fstat(1).st_mode)\n'
            'assert stat.S_ISFIFO(os.fstat(2).st_mode)\n'
            'with os.fdopen(1, "wb", closefd=False) as out:\n'
            '    out.write(bytes(range(256)) * 8192)\n'
            'os.write(2, b"stderr-tail\\x00\\xff")\n')
        self.assertEqual(result['exit_code'], 0)
        self.assertFalse(result['timed_out'])
        self.assertEqual(result['cleanup_error'], '')
        self.assertEqual(self.log.read_bytes(), payload + b'stderr-tail\x00\xff')

    def test_timeout_preserves_output_without_waiting_for_eof(self):
        start = time.monotonic()
        result = self.run_script('import time\nprint("before timeout", flush=True)\n'
                                 'time.sleep(30)\n', seconds=0.2)
        self.assertLess(time.monotonic() - start, 4)
        self.assertTrue(result['timed_out'])
        self.assertEqual(self.log.read_bytes(), b'before timeout\n')

    def test_continuous_output_cannot_starve_timeout(self):
        start = time.monotonic()
        result = self.run_script('import os\nwhile True: os.write(1, b"x" * 8192)\n',
                                 seconds=0.15)
        self.assertTrue(result['timed_out'])
        self.assertLess(time.monotonic() - start, 4)
        self.assertGreater(self.log.stat().st_size, 0)

    def test_interrupt_flushes_pending_bytes_and_reaps(self):
        process = mock.Mock(pid=100, returncode=0)
        process.wait.side_effect = KeyboardInterrupt
        def launch(command, **kwargs):
            self.assertTrue(stat.S_ISFIFO(os.fstat(kwargs['stdout'].fileno()).st_mode))
            os.write(kwargs['stdout'].fileno(), b'before interrupt\xff')
            return process
        with mock.patch.object(repro.subprocess, 'Popen', side_effect=launch), \
                mock.patch.object(repro.execution, 'Descendants'), \
                mock.patch.object(repro, 'stop_group', return_value=True) as reap:
            with self.assertRaises(KeyboardInterrupt):
                repro.attempt(self.script, self.work, {}, None, self.log, 1)
        reap.assert_called_once_with(process)
        self.assertEqual(self.log.read_bytes(), b'before interrupt\xff')

    def test_unclosed_writer_is_bounded_and_never_reported_as_success(self):
        held = []
        process = mock.Mock(pid=100, returncode=0)
        def launch(command, **kwargs):
            held.append(os.dup(kwargs['stdout'].fileno()))
            os.write(held[0], b'pending tail')
            return process
        try:
            start = time.monotonic()
            with mock.patch.object(repro.subprocess, 'Popen', side_effect=launch), \
                    mock.patch.object(repro.execution, 'Descendants'), \
                    mock.patch.object(repro, 'stop_group', return_value=True):
                result = repro.attempt(self.script, self.work, {}, None, self.log, 1)
            self.assertLess(time.monotonic() - start, 2)
            self.assertIn('日志可能不完整', result['cleanup_error'])
            self.assertTrue(self.log.read_bytes().startswith(b'pending tail'))
            self.assertIn('日志可能不完整', self.log.read_text())
            self.assertEqual(repro.verdict(result, repro.inspect_output(self.log))[0],
                             '测试本身出错')
        finally:
            for fd in held:
                os.close(fd)

    def test_log_write_failure_propagates_after_cleanup(self):
        def failed_drain(*args):
            raise OSError('synthetic disk failure')
        process = mock.Mock(pid=100, returncode=0)
        with mock.patch.object(repro.subprocess, 'Popen', return_value=process), \
                mock.patch.object(repro.execution, 'Descendants'), \
                mock.patch.object(repro, 'drain_output', side_effect=failed_drain), \
                mock.patch.object(repro, 'stop_group', return_value=True) as reap:
            with self.assertRaisesRegex(OSError, 'synthetic disk failure'):
                repro.attempt(self.script, self.work, {}, None, self.log, 1)
        reap.assert_called_once_with(process)

    def test_access_denial_matrix_including_success_and_wrapped_diagnostics(self):
        for diagnostic in ('PermissionError: synthetic',
                           "OSError: [Errno 1] Operation not permitted: '/fixture'",
                           'cat: /fixture: Permission denied',
                           'PREP_ERROR: PermissionError: denied',
                           'AssertionError: subprocess failed: Operation not permitted'):
            self.log.write_bytes(b'\xff\n' + diagnostic.encode() + b'\n')
            for code in (0, 1, 2, -9):
                with self.subTest(diagnostic=diagnostic, code=code):
                    result = dict(exit_code=code, timed_out=False, launch_error='')
                    verdict, reason = repro.verdict(result, repro.inspect_output(self.log))
                    self.assertEqual(verdict, '环境受限：访问被拒绝')
                    self.assertEqual(reason, diagnostic)

    def test_executor_error_keeps_priority_over_denial(self):
        for key, value in (('timed_out', True), ('launch_error', 'launch'),
                           ('cleanup_error', 'cleanup')):
            result = dict(exit_code=1, timed_out=False, launch_error='')
            result[key] = value
            self.assertEqual(repro.verdict(result, {'access_denied': 'PermissionError'})[0],
                             '测试本身出错')


class DenialSummaryTests(Fixture):
    def test_denial_stops_retry_and_sets_summary_and_command_exit(self):
        self.script('test_denied.py', 'print("PermissionError: synthetic denial")\n'
                    'print("ModuleNotFoundError: No module named \'frclyo\'")\n'
                    'raise SystemExit(2)\n')
        code, out, err = self.invoke('--框架', '交付')
        self.assertEqual(code, 1, err)
        self.assertIn('环境受限：访问被拒绝', out)
        self.assertIn('仍复现 0；没复现 0；测试本身出错 0；环境受限 1', out)
        self.assertEqual(len(self.launches), 1)

    def test_zero_one_two_denials_all_count_and_later_test_still_runs(self):
        for code in (0, 1, 2):
            self.script('test_denied_%d.py' % code,
                        'print("Operation not permitted")\nraise SystemExit(%d)\n' % code)
        self.script('test_z_ok.py', 'print("later test completed")')
        code, out, err = self.invoke()
        self.assertEqual(code, 1, err)
        self.assertIn('复现 0；没复现 1；测试本身出错 0；环境受限 3', out)
        self.assertIn('test_z_ok.py"\texit=0\t没复现', out)
        self.assertEqual(len(self.launches), 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)
