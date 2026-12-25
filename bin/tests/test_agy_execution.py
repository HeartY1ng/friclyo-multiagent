"""用实测协议核对 agy 回执，防止退出 0 或早期成功掩盖失败。"""
import hashlib
import json
import os
from unittest import mock
from agy_support import AgyCase, FIXTURES
from frclyo import execution as ex


class AgyExecutionTests(AgyCase):
    def test_real_success_samples(self):
        # 每份样本都验证精确结果字节、最后用量、会话与 DONE 工具计数。
        for name in ('2-stream.jsonl','3c-probe.jsonl','3d-probe.jsonl','3e-probe.jsonl','3f-probe.jsonl'):
            with self.subTest(name=name):
                data = (FIXTURES / name).read_bytes()
                events = [json.loads(line) for line in data.splitlines()]
                last = [e['result'] for e in events if e['event'] == 'result'][-1]
                rc, rec, run = self.finish(data)
                self.assertEqual(rc, 0)
                self.assertEqual(rec['状态'], '执行完成')
                self.assertEqual((run / '结果.txt').read_bytes(), last['response'].encode())
                self.assertEqual(rec['结果sha256'], hashlib.sha256(last['response'].encode()).hexdigest())
                self.assertEqual(rec['threadId'], last['conversation_id'])
                self.assertEqual(rec['思考档位'], '默认')
                self.assertEqual(rec['CLI版本'], '1.5.18')
                self.assertEqual(rec['工具调用数'], sum(e['event']=='step_update' and
                    e['step_update']['step_type']=='tool' and e['step_update']['state']=='DONE' for e in events))
                self.assertEqual(rec['用量'], {'input_tokens':last['usage']['input_tokens'],
                    'output_tokens':last['usage']['output_tokens'], 'cached_input_tokens':last['usage']['cache_read_tokens'],
                    'reasoning_output_tokens':last['usage']['thinking_tokens']})
                for key in ('命令网络','网页搜索','快速档','变体','模型清单来源','网络'):
                    self.assertNotIn(key, rec)

    def test_login_error_and_soft_denial(self):
        for name, error in [('3a-home.jsonl','authentication failed'), ('3b-probe.jsonl','权限软拒绝：')]:
            with self.subTest(name=name):
                rc, rec, run = self.finish((FIXTURES/name).read_bytes())
                self.assertEqual(rc, 1)
                self.assertEqual(rec['状态'], '失败')
                self.assertIn(error, '\n'.join(rec['错误']))
                self.assertIsNone(rec['结果sha256'])
                self.assertFalse((run/'结果.txt').exists())

    def test_empty_missing_invalid_and_last_result(self):
        success = (FIXTURES/'2-stream.jsonl').read_bytes()
        for response in ('', ' \n', None, 7, ['text']):
            data = success + json.dumps({'event':'result','result':{'status':'SUCCESS','response':response}}).encode()
            rc, rec, _ = self.finish(data)
            self.assertEqual(rc, 1)
            self.assertIn('response', '\n'.join(rec['错误']))
            self.assertIsNone(rec['结果sha256'])
        for data in (b'{}\nnot-json\n', success+b'{"event":"result","result":null}\n'):
            rc, rec, _ = self.finish(data)
            self.assertEqual(rc, 1)
            self.assertIn('result', '\n'.join(rec['错误']))

    def test_nonempty_denial_and_nonzero_exit_never_complete(self):
        data = json.dumps({'event':'result','result':{'status':'SUCCESS','response':'partial',
                           'denied_actions':[{'action':'write_file'}]}}).encode()
        self.assertIn('权限软拒绝：', '\n'.join(self.finish(data)[1]['错误']))
        rc, rec, _ = self.finish((FIXTURES/'2-stream.jsonl').read_bytes(), rc=2)
        self.assertEqual(rc, 2)
        self.assertEqual(rec['状态'], '失败')

    def test_timeout_and_unreaped(self):
        # 超时保持 124；无法确认回收时不发布正文。
        for reaped in (True, False):
            rc, rec, _ = self.finish(b'', rc=124, timed_out=True, reaped=reaped)
            self.assertEqual((rc, rec['状态']), (124, '超时'))
            self.assertIsNone(rec['结果sha256'])

    def test_result_limit_and_forged_result(self):
        data = (FIXTURES/'2-stream.jsonl').read_bytes()
        with mock.patch.dict(os.environ, WORKER_RESULT_MAX_BYTES='2'):
            rc, rec, _ = self.finish(data)
        self.assertEqual(rc, 1)
        self.assertIn('上限', '\n'.join(rec['错误']))
        run = self.root/'交付/T/r1'
        (run/'结果.txt').write_text('伪造结果')
        rc, rec, _ = self.finish(b'{}')
        self.assertEqual(rc, 1)
        self.assertIsNone(rec['结果sha256'])
        (run/'结果.txt').unlink()
        outside = self.base/'sentinel'
        outside.write_text('不变')
        (run/'结果.txt').symlink_to(outside)
        self.assertEqual(self.finish(data)[0], 1)
        self.assertEqual(outside.read_text(), '不变')

    def test_supervise_cli_full_prompt_and_timeout_code(self):
        # 用桥接替身核对完整正文，末尾换行不可被 shell 吃掉。
        task = self.base/'任务.txt'
        task.write_bytes('正文\r\n\n'.encode('utf-8'))
        args = ['execution', 'supervise', 'agy', 'control', '10', str(os.getppid()), '0', '', str(task), 'fake-agy']
        with mock.patch('sys.argv', args), mock.patch.object(ex, 'supervise', return_value=124) as run:
            self.assertEqual(ex.main(), 124)
        self.assertEqual(run.call_args.args[0], ['fake-agy','-p','正文\r\n\n'])
        self.assertEqual(run.call_args.args[5], 124)
        self.assertEqual(run.call_args.kwargs, {'worker':'agy'})

    def test_agy_never_starts_network_wait(self):
        task = self.base/'task'
        task.write_text('x')
        control = self.base/'control'
        control.mkdir()
        with mock.patch.object(ex, 'NetworkWait') as network, \
                mock.patch.object(ex.subprocess, 'Popen', side_effect=OSError('fixture')) as child:
            self.assertEqual(ex.supervise(['fake'], task, control, 1, os.getppid(),124,worker='agy'),125)
        network.assert_not_called()
        self.assertEqual(child.call_args.kwargs['env']['HOME'], str(self.home))

    def test_monitor_marks_total_timeout_and_reaps(self):
        # 时间和进程均为替身，只测试超时状态及回收调用，不访问系统进程表。
        child = mock.Mock()
        child.poll.return_value = None
        status, reason = {}, [0]
        with mock.patch.object(ex, 'Descendants'), mock.patch.object(ex.time, 'monotonic', side_effect=[0,0,2,2,2]), \
                mock.patch.object(ex, 'reap_group', return_value=True) as reap:
            ex.monitor_process(child,1,os.getppid(),0,124,reason,lambda _:None,status)
        self.assertEqual(reason,[124])
        self.assertEqual(status, {'timed_out':True,'group_reaped':True})
        reap.assert_called_once_with(child)
