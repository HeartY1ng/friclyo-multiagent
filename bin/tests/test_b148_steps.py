"""B148: exhausted OpenCode output must not produce a successful receipt."""
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import execution as ex, dispatch

class StepsTests(unittest.TestCase):
    def receipt(self, text):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            base = Path(tmp).resolve()
            run, control = base/'run', base/'control'
            run.mkdir(); control.mkdir()
            ex.write_json(control/'status.json', dict(rc=0, timed_out=False, group_reaped=True, errors=[]))
            (control/'events.jsonl').write_text(
                json.dumps({'type':'step_start'})+'\n'+
                json.dumps({'type':'text','part':{'text':text}})+'\n'+
                json.dumps({'type':'step_finish','part':{'reason':'stop'}})+'\n')
            (control/'stderr.log').write_text('')
            (control/'代理.stdout').write_text('{"拒绝次数":0}\n')
            with patch('frclyo.models.observe', return_value='unknown'):
                rc = ex.finalize('opencode', run, control, 'T','r1','fake','', 'start','end','sha')
            return rc, json.loads((run/'回执.json').read_text())

    def test_exhausted(self):
        rc, receipt = self.receipt('已达到本代理的最大步骤限制，工具已禁用。以下为纯文本汇总。\n交付文件还没写。')
        self.assertNotEqual(rc, 0, 'B148: 步数用完仍返回成功')
        self.assertEqual(receipt['状态'], '失败')
        self.assertIn('步数用完', ' '.join(receipt['错误']))

    def test_normal(self):
        rc, receipt = self.receipt('完成：交付文件已写好。')
        self.assertEqual((rc, receipt['状态']), (0, '执行完成'))

    def test_runtime_config(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            runtime=Path(tmp).resolve()
            for steps in (40,85):
                rnd='r'+str(steps)
                original='{"permission":{"read":"deny"},"agent":{"worker":{"steps":40,"mode":"primary"}}}'
                bridge=[sys.executable,'-B','-c',
                        'import sys;sys.path.insert(0,sys.argv.pop(1));from frclyo.execution import main;sys.exit(main())',
                        str(Path(ex.__file__).resolve().parents[1]),'steps-config',original]
                result=subprocess.run(bridge,env=dict(os.environ,OPENCODE_WORKER_STEPS=str(steps)),capture_output=True,text=True)
                if result.returncode: raise RuntimeError(result.stderr)
                content=result.stdout.strip()
                ex.prepare_runtime(runtime,'T',rnd,content)
                self.assertEqual(json.loads(content)['agent']['worker']['steps'],steps)
                data=json.loads((runtime/('worker-T.'+rnd+'.json')).read_text())
                self.assertEqual(data['agent']['worker']['steps'],steps)
                self.assertEqual(data['agent']['worker']['mode'],'primary')
                self.assertEqual(data['permission'],{'read':'deny'})

    def test_quoted_limit_is_not_failure(self):
        rc,receipt=self.receipt('已完成测试。样例文字：已达到本代理的最大步骤限制。')
        self.assertEqual(rc,0)
        rc,receipt=self.receipt('You have reached the maximum number of steps allowed for this agent.')
        self.assertNotEqual(rc,0)

    def test_queue_steps(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            base=Path(tmp).resolve(); (base/'card').write_text('task'); (base/'inputs').mkdir()
            cfg={'work_dir':str(base),'deliver_dir':str(base/'交付'),'ledger_file':str(base/'ledger')}
            job={'任务':'T','工人':'opencode','模型':'fake/model','变体':'','超时':30,'卡':str(base/'card'),'输入':str(base/'inputs')}
            with patch.object(dispatch.ledger,'read_events',return_value=[]), patch.object(dispatch.ledger,'fold',return_value={'T':{'状态':'开卡'}}), patch.object(dispatch.models,'dispatch_catalog',return_value={'fake/model':['']}):
                for steps in (None, 85):
                    raw=dict(job)
                    if steps is not None: raw['步数']=steps
                    jobs,errors=dispatch.validate_queue([raw],cfg)
                    self.assertEqual(errors, [])
                    _,env=dispatch.worker_command(jobs[0])
                    self.assertEqual(env.get('OPENCODE_WORKER_STEPS'),str(steps or 40))
                for value in (0,-1,True,'40',1.5):
                    self.assertTrue(dispatch.validate_queue([dict(job,步数=value)],cfg)[1])

if __name__=='__main__': unittest.main()
