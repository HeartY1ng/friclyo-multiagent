"""B153: finite fake worker, actual supervisor, no network or real credentials."""
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frclyo import execution as ex
class NetworkTests(unittest.TestCase):
    def run_worker(self,code, direct_child=True):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            base=Path(tmp).resolve(); control=base/'control'; control.mkdir()
            (base/'task').write_text('fake task'); (base/'结果.txt').write_text('already delivered')
            # The fixture never spawns descendants. This unit path replaces only the
            # host process-table dependency; a separate integration test keeps it real.
            def reap(child):
                if child.poll() is None: child.terminate()
                child.wait(timeout=2)
                return True
            with contextlib.ExitStack() as stack:
                if direct_child:
                    stack.enter_context(patch.object(ex,'Descendants',return_value=Mock()))
                    stack.enter_context(patch.object(ex,'reap_group',side_effect=reap))
                stack.enter_context(patch.dict(os.environ,CODEX_WORKER_NETWORK_TIMEOUT='1'))
                rc=ex.supervise([sys.executable,'-B','-c',code],base/'task',control,3,os.getppid(),124)
            status=json.loads((control/'status.json').read_text())
            if not status['group_reaped'] or any('监督器失败' in e for e in status['errors']):
                raise RuntimeError('准备/环境失败: '+repr(status))
            with patch('frclyo.models.observe',return_value='unknown'):
                ex.finalize('codex',base,control,'T','r1','fake','high','start','end','sha')
            return rc,status,json.loads((base/'回执.json').read_text())
    def test_disconnect(self):
        rc,status,receipt=self.run_worker('import json,time\nfor i in range(40):\n print(json.dumps({"type":"error","message":"Reconnecting... waiting for network (Connection failed: error sending request)"}),flush=True)\n time.sleep(.1)')
        self.assertFalse(status['timed_out'],'B153: 持续断网仍等到总超时')
        self.assertNotEqual(rc,0)
        self.assertIn('网络中断',' '.join(receipt['错误']))
        self.assertEqual(receipt['状态'],'失败')
        self.assertIsNotNone(receipt['结果sha256'])
    def test_stream_timer(self):
        clock=[0.0]
        with patch.object(ex.time,'monotonic',side_effect=lambda:clock[0]):
            wait=ex.NetworkWait(600)
            message=json.dumps({'type':'error','message':'Reconnecting... waiting for network'}).encode()+b'\n'
            for piece in (message[:15],message[15:]): wait.feed(piece)
            self.assertFalse(wait.expired())
            clock[0]=599
            wait.feed(message)  # repeated retry must not postpone the deadline
            wait.feed(b'{broken}\n{"type":"error","message":"unrelated"}\n')
            self.assertFalse(wait.expired())
            clock[0]=600
            self.assertTrue(wait.expired())
            wait.feed(b'{"type":"item.completed","item":{"type":"agent_message"}}\n')
            self.assertFalse(wait.expired())
            clock[0]=2000
            self.assertFalse(wait.expired())
            wait.feed(b'{"type":"item.completed","item":{"text":"Reconnecting... waiting for network"}}\n')
            self.assertFalse(wait.expired())
            wait.feed(b'x'*(1024*1024+1)+b'\n'+message)
            self.assertLess(len(wait.pending),1024*1024)
            clock[0]=2600
            self.assertTrue(wait.expired())

    def test_disconnect_process_tree(self):
        self.run_worker('import json,time;print(json.dumps({"type":"error","message":"Reconnecting... waiting for network"}),flush=True);time.sleep(4)', direct_child=False)

    def test_local_events_preserve_outage(self):
        outage = {'type': 'error', 'message': 'Reconnecting... waiting for network'}
        local = [{'type': kind, 'item': {'type': item_type}}
                 for kind in ('item.started', 'item.updated', 'item.completed')
                 for item_type in ('command_execution', 'file_change', 'mcp_tool_call',
                                   'web_search', 'todo_list', 'unknown')]
        local += [{'type': 'thread.started'}, {'type': 'turn.started'},
                  {'type': 'item.completed'}, {'type': 'item.updated', 'item': None}]
        for event in local:
            for retry in (False, True):
                with self.subTest(event=event, retry=retry):
                    clock = [0.0]
                    with patch.object(ex.time, 'monotonic', side_effect=lambda: clock[0]):
                        wait = ex.NetworkWait(600)
                        def feed(value):
                            wait.feed((json.dumps(value) + '\n').encode())
                        feed(outage)
                        clock[0] = 590
                        feed(event)
                        if retry:
                            clock[0] = 591
                            feed(outage)
                        self.assertEqual(wait.since, 0, 'B156: 本地事件清除了断网起点')
                        clock[0] = 599
                        self.assertFalse(wait.expired())
                        clock[0] = 600
                        self.assertTrue(wait.expired())

    def test_model_progress_resets_outage(self):
        recovery = [{'type': kind, 'item': {'type': item_type}}
                    for kind in ('item.started', 'item.updated', 'item.completed')
                    for item_type in ('agent_message', 'reasoning')]
        recovery.append({'type': 'turn.completed'})
        for event in recovery:
            with self.subTest(event=event):
                clock = [0.0]
                with patch.object(ex.time, 'monotonic', side_effect=lambda: clock[0]):
                    wait = ex.NetworkWait(600)
                    error = b'{"type":"error","message":"Reconnecting... waiting for network"}\n'
                    wait.feed(error)
                    clock[0] = 590
                    wait.feed((json.dumps(event) + '\n').encode())
                    self.assertIsNone(wait.since)
                    clock[0] = 600
                    self.assertFalse(wait.expired())
                    wait.feed(error)  # a new outage gets its own deadline
                    clock[0] = 1199
                    self.assertFalse(wait.expired())
                    clock[0] = 1200
                    self.assertTrue(wait.expired())

    def test_normal_and_recovered(self):
        for prefix in ('','print(json.dumps({"type":"error","message":"Reconnecting... waiting for network"}),flush=True);time.sleep(.2);'):
            code='import json,time;'+prefix+'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"working"}}),flush=True);time.sleep(1.1);print(json.dumps({"type":"turn.completed"}),flush=True)'
            rc,status,receipt=self.run_worker(code)
            self.assertEqual((rc,receipt['状态']),(0,'执行完成'))
if __name__=='__main__': unittest.main()
