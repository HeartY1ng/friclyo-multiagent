"""离线跑假 agy 的完整查询路径，验证限时、缓存、页面和回执汇总。"""
from datetime import datetime, timedelta, timezone
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import unittest
from unittest.mock import patch

from regression_support import board_fixture, card, http, run_js, write_json


# 原始四行来自任务附带的 agy usage 样本；最后一行要保留尾随制表符。
SAMPLE = ("Gemini Models\tWeekly Limit Remaining\t70%\t2026-12-13T18:56:00Z\n"
          "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-12-11T11:30:37Z\n"
          "Claude and GPT models\tWeekly Limit Remaining\t99%\t2026-12-17T08:18:09Z\n"
          "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n")


class AgyQuotaTests(unittest.TestCase):
    def fake_command(self, board, base, script):
        """配置私有可执行替身，只允许 usage；不会接触真实 CLI、网络或登录材料。"""
        command = base / 'fake agy'
        command.write_text('#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = usage ] || exit 3\n' + script)
        command.chmod(0o700)
        board.CONFIG['agy'] = {'path': str(command)}

    def test_sample_and_empty_reset(self):
        # 经命令发现、执行、解析和缓存检查全部四行，零剩余和未知重置各有含义。
        with board_fixture() as (b, base):
            self.fake_command(b, base, "cat <<'SAMPLE'\n" + SAMPLE + "SAMPLE\n")
            b.refresh_health('agy')
            self.assertNotIn('错误', b.HEALTH['agy'])
            rows = b.HEALTH['agy']['窗口']
            self.assertEqual([(w['模型组'], w['名字'], w['剩余']) for w in rows], [
                ('Gemini Models', 'Weekly Limit Remaining', 70), ('Gemini Models', 'Five Hour Limit Remaining', 0),
                ('Claude and GPT models', 'Weekly Limit Remaining', 99),
                ('Claude and GPT models', 'Five Hour Limit Remaining', 100)])
            self.assertEqual(rows[0]['重置'], datetime(2026, 12, 13, 18, 56, tzinfo=timezone.utc).timestamp())
            self.assertIsNone(rows[-1]['重置'])
            with patch.object(b, 'check_agy_quota', side_effect=AssertionError('读取页面不应运行命令')) as probe:
                self.assertEqual(b.build_state()['健康']['agy']['窗口'], rows)
                self.assertEqual(b.build_state()['健康']['agy']['窗口'], rows)
                probe.assert_not_called()

    def test_missing_command_is_local_failure(self):
        # 显式指定不存在的替身，检查失败快照、同页其他额度以及警报列表。
        with board_fixture() as (b, base):
            b.CONFIG['agy'] = {'path': str(base / 'absent')}
            b.HEALTH['codex'] = {'已用': 12}
            b.refresh_health('agy')
            state = b.build_state()
            self.assertIn('找不到', state['健康']['agy']['错误'])
            self.assertEqual(state['健康']['codex'], {'已用': 12})
            self.assertFalse(any('agy' in str(row) for row in state['要你处理']))

    def test_timeout_reaps_child(self):
        # 用 exec 保留 PID；限时返回后内核应已找不到该进程。
        with board_fixture() as (b, base):
            self.fake_command(b, base, 'echo $$ > "${0%/*}/pid"\nexec sleep 60\n')
            with patch.object(b, 'AGY_TIMEOUT', 0.4):
                b.refresh_health('agy')
            self.assertEqual(b.HEALTH['agy']['错误'], '查询超时')
            with self.assertRaises(ProcessLookupError):
                os.kill(int((base / 'pid').read_text()), 0)

    def test_success_reaps_leftover_group_member(self):
        # 命令正常退出后，还有已关闭输出的同组后代；检查成功结果和组内收尾两件事。
        with board_fixture() as (b, base):
            self.fake_command(b, base, 'sleep 8 >/dev/null &\necho $! > "${0%/*}/pid"\n' +
                              "cat <<'SAMPLE'\n" + SAMPLE + "SAMPLE\n")
            self.assertEqual(len(b.check_agy_quota()['窗口']), 4)
            self.assert_process_gone(int((base / 'pid').read_text()))

    def assert_process_gone(self, pid):
        # 系统负责收养并回收孤儿，允许短暂的僵尸状态，不会给数字 PID 发送终止信号。
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail('测试进程仍存在')

    def test_service_signals_reap_query_group(self):
        # 运行真正的 main 与查询线程；用假监听器和限时命令隔离主机端口与账号。
        helper = """
import sys, time
from unittest.mock import Mock, patch
from regression_support import board_fixture
with board_fixture() as (b, base):
    b.CONFIG['agy'] = {'path': sys.argv[1]}
    server = Mock()
    server.handle_request.side_effect = lambda: time.sleep(0.02)
    with patch.object(b, 'ThreadingHTTPServer', return_value=server), patch.object(b, 'BACKGROUND', True), \
            patch.object(b, 'check_codex_quota', return_value={}), patch.object(b, 'check_balances', return_value=[]), \
            patch.object(b.audit, 'check', return_value={}):
        b.main()
"""
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig), board_fixture() as (b, base):
                # SIGINT 用例关闭管道但继续运行，同时覆盖读完输出后仍需取消的路径。
                close_pipe = 'exec >&-\n' if sig == signal.SIGINT else ''
                self.fake_command(b, base, close_pipe + 'sleep 8 &\necho "$$ $!" > "${0%/*}/pids"\nwait\n')
                command = b.CONFIG['agy']['path']
                with subprocess.Popen([sys.executable, '-B', '-c', helper, command],
                                      cwd=Path(__file__).parent) as service:
                    try:
                        deadline = time.monotonic() + 4
                        pidfile = base / 'pids'
                        while time.monotonic() < deadline and not (pidfile.exists() and pidfile.stat().st_size):
                            time.sleep(0.01)
                        pids = [int(value) for value in pidfile.read_text().split()]
                        self.assertEqual(len(pids), 2)
                        group = os.getpgid(pids[0])
                        self.assertEqual(os.getpgid(pids[1]), group)
                        service.send_signal(sig)
                        self.assertEqual(service.wait(timeout=3), 0)
                        for pid in [group] + pids:
                            self.assert_process_gone(pid)
                    finally:
                        if service.poll() is None:
                            service.kill()

    def test_missing_window_keeps_last_observation(self):
        # 首次只有两行；之后漏回、重复漏回和恢复均按实际的模型组与窗口名判断。
        with board_fixture() as (b, base):
            lines = SAMPLE.splitlines(keepends=True)[:2]
            for at, sample in enumerate([lines, lines[:1], lines[:1], lines], 1):
                with patch.object(b, 'check_agy_quota', return_value={
                        '窗口': b.parse_agy_quota(''.join(sample).encode()), '更新时间': at}):
                    b.refresh_health('agy')
                rows = b.HEALTH['agy']['窗口']
                self.assertEqual(len(rows), 2)
                if at in (2, 3):
                    self.assertTrue(rows[1]['本次未返回'])
                    self.assertEqual((rows[1]['剩余'], rows[1]['更新时间']), (0, 1))
                else:
                    self.assertNotIn('本次未返回', rows[1])

    def test_strict_state_isolates_invalid_counts(self):
        # 走内存 HTTP 路由，用严格解码器检查当前项目和不相关项目都能正常刷新。
        def reject(token):
            raise AssertionError(token)
        for usages in ([{'output_tokens': '3'}], [{'input_tokens': -1}], [{'output_tokens': True}],
                       [{'input_tokens': float('nan')}], [{'output_tokens': float('inf')}],
                       [{'input_tokens': 1e308, 'output_tokens': 1e308}], [{'output_tokens': 1e308}] * 2):
            with self.subTest(usages=usages), board_fixture() as (b, base):
                task = card(b)
                b.HEALTH['codex'] = {'已用': 17}
                for i, usage in enumerate(usages):
                    path = base / 'deliver_dir' / task / ('r%d' % i)
                    path.mkdir(parents=True)
                    write_json(path / '回执.json', {'工人': 'agy', '退出码': 0, '用量': usage})
                for url in ('/api/state', '/api/state?project=other'):
                    status, body = http(b, url)
                    self.assertEqual(status, 200)
                    state = json.loads(body, parse_constant=reject)
                    self.assertEqual(state['健康']['agy用量'], {'今天': None, '本周': None})
                    self.assertEqual(state['健康']['codex']['已用'], 17)
                    if url == '/api/state':
                        self.assertIsNone(state['最近完成'][0]['tokens'])
                self.assertEqual(b.norm_usage({'input': 7, 'output': '3', 'cached_input_tokens': -1}),
                                 {'输入': 7, '输出': None, '缓存读取': None})

    def test_receipt_scan_independent_and_partial(self):
        # 账本失败时仍显示 13；一个同级目录无法枚举时，同样的数值须带部分标记。
        with board_fixture() as (b, base):
            root = base / 'deliver_dir'
            path = root / 'GOOD' / 'r1'
            path.mkdir(parents=True)
            write_json(path / '回执.json', {'工人': 'agy', '用量': {'input_tokens': 10, 'output_tokens': 3}})
            (root / 'BAD').mkdir()
            listdir = os.listdir
            def partly_readable(path):
                if Path(path) == root / 'BAD':
                    raise PermissionError()
                return listdir(path)
            with patch.object(b, 'read_ledger', side_effect=ValueError('测试账本')):
                state = b.build_state()
                self.assertTrue(any('读账本失败' in r.get('细节', '') for r in state['要你处理']))
                self.assertEqual(state['健康']['agy用量'], {'今天': 13, '本周': 13})
                with patch.object(os, 'listdir', side_effect=partly_readable):
                    self.assertEqual(b.build_state()['健康']['agy用量'], {'今天': 13, '本周': 13, '部分': True})
                with patch.object(b, 'probe_deliver', return_value='根目录不可读'):
                    self.assertIsNone(b.build_state()['健康']['agy用量'])

    def test_bad_encoding_and_malformed_output(self):
        # 乱码、坏列、过界比例、坏日期和非零退出都不能变成余额或泄漏命令原文。
        with board_fixture() as (b, base):
            for script in ["printf '\\377'", "echo unrecognized", "printf 'G\\tW\\t101%%\\t\\n'",
                           "printf 'G\\tW\\t90%%\\tno-date\\n'", "echo private-diagnostic >&2; exit 1"]:
                with self.subTest(script=script):
                    self.fake_command(b, base, script)
                    b.refresh_health('agy')
                    self.assertTrue(b.HEALTH['agy']['错误'])
                    self.assertNotIn('private-diagnostic', str(b.HEALTH))

    def test_receipts_across_local_day_and_week(self):
        # 周内、上周、未来及其他工人混放，切换项目仍应显示全账户已记录用量。
        with board_fixture() as (b, base):
            at = datetime(2026, 12, 11, 10)
            monday = datetime(2026, 12, 7)
            for i, (worker, end) in enumerate([('agy', at), ('agy', monday),
                                               ('agy', monday - timedelta(seconds=1)),
                                               ('codex', at), ('agy', at + timedelta(seconds=1))]):
                path = base / 'deliver_dir' / 'TEST-usage' / ('r%d' % i)
                path.mkdir(parents=True)
                stamp = end.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                write_json(path / '回执.json', {'工人': worker, '结束': stamp, '退出码': 0,
                           '用量': {'input_tokens': 10, 'output_tokens': 3, 'cached_input_tokens': 9}})
            # 再放入旧式回执，工人取运行信息，结束取回执修改时间。
            old = base / 'deliver_dir' / 'TEST-usage' / 'r9'
            old.mkdir()
            write_json(old / '运行信息.json', {'工人': 'agy'})
            write_json(old / '回执.json', {'退出码': 0, '用量': {'output_tokens': 3}})
            os.utime(old / '回执.json', (at.timestamp(), at.timestamp()))
            with patch.object(b, 'now', return_value=at.timestamp()):
                self.assertEqual(b.build_state('其他项目')['健康']['agy用量'], {'今天': 16, '本周': 29})

    def test_render_quota_and_failure(self):
        # 在真实渲染函数中核对转义、空重置与失败后的今日/本周数字。
        result = run_js('agy 额度格', '''
const h = {agy:{窗口:[{模型组:'<组>',名字:'五小时',剩余:0,重置:null}]}, agy用量:{今天:0,本周:13}};
renderHealth(h);
assert(elements.health.innerHTML.includes('&lt;组&gt;'));
assert(elements.health.innerHTML.includes('剩余 0%'));
assert(elements.health.innerHTML.includes('重置时间未提供'));
// 缺失窗口仍展示旧采样时间；次数窗口同时给出可读百分比。
h.agy.窗口[0].本次未返回=true;
h.agy.窗口[0].更新时间=123;
h.余额=[{名字:'GLM',额度:[{名字:'MCP',已用:3,限额:10,单位:'次'}]}];
h.agy用量.部分=true;
renderHealth(h);
assert(elements.health.innerHTML.includes('本次未返回'));
assert(elements.health.innerHTML.includes('data-health-updated="123"'));
assert(elements.health.innerHTML.includes('3次 / 10次（30%）'));
assert(elements.health.innerHTML.includes('小计（部分）'));
h.agy.错误 = '查询超时';
renderHealth(h);
assert(elements.health.innerHTML.includes('agy 额度：读取失败（查询超时）'));
assert(!elements.health.innerHTML.includes('剩余 0%'));
assert(elements.health.innerHTML.includes('今天 0 / 本周 13'));
assert(elements.health.innerHTML.includes('Google 只给百分比，不给次数'));
''')
        self.assertEqual(result.returncode, 0, result.stderr)
