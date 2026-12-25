"""真实 bash 入口配假 agy：验证任务、参数、环境、输入复制和独占轮次。"""
import json
import os
from pathlib import Path
import subprocess
from agy_support import AgyCase, BIN

# 替身只交固定协议结果，记录无凭据的运行条件；不调用真实模型或网络。
FAKE = r'''
import json, os, sys
from pathlib import Path
if sys.argv[1:]==['--version']:
    print('1.5.18');sys.exit(0)
args=sys.argv[1:]
source=sys.stdin.read()
prompt=args[args.index('-p')+1]
assert prompt==source and prompt.endswith('任务正文\n\n')
Path('invocation.json').write_text(json.dumps({'args':args,'cwd':os.getcwd(),'home':os.environ['HOME'],
    'tmp':os.environ['TMPDIR'],'leaked_names':[k for k in os.environ if any(w in k.upper() for w in ('KEY','SECRET','TOKEN'))],
    'proxy':os.environ.get('https_proxy')}))
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'完成\n','conversation_id':'fake-thread',
'usage':{'input_tokens':10,'output_tokens':2,'cache_read_tokens':3,'thinking_tokens':1}}}))
'''


class AgyWorkerTests(AgyCase):
    def setUp(self):
        super().setUp()
        fake=self.script('fake-agy',FAKE)
        self.cfg_path.write_text(json.dumps({'agy':{'path':str(fake)}}))
        self.card=self.base/'card.txt'
        self.card.write_text('项目：测试\n任务正文\n\n')
        self.inputs=self.base/'input'
        self.inputs.mkdir()
        (self.inputs/'sample.txt').write_text('输入样本')

    def launch(self, rnd='r1', level='', timeout='10'):
        env=dict(os.environ,WORKER_INPUT_DIR=str(self.inputs),FIXTURE_API_KEY='fake',
                 FIXTURE_SECRET='fake',FIXTURE_TOKEN='fake',https_proxy='http://fixture.invalid')
        return subprocess.run(['/bin/bash',str(BIN/'agy-worker.sh'),'T',rnd,str(self.card),
                              'claude-opus-5-5-high',level,timeout],env=env,capture_output=True,text=True,timeout=25)

    def test_full_entry_and_existing_round_rejected(self):
        result=self.launch(level='high')
        run=self.root/'交付/T/r1'
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        rec=json.loads((run/'回执.json').read_text())
        self.assertEqual((rec['状态'],rec['思考档位'],rec['CLI版本']),('执行完成','high','1.5.18'))
        called=json.loads((run/'invocation.json').read_text())
        self.assertEqual(called['home'],str(self.home))
        self.assertEqual(called['tmp'],str(run/'.tmp'))
        self.assertEqual(called['cwd'],str(run))
        self.assertEqual(called['leaked_names'],[])
        # 代理必须透传，否则本机经代理才能连上的 agy 会断网。
        self.assertEqual(called['proxy'],'http://fixture.invalid')
        for flag in ('--sandbox','--dangerously-skip-permissions','--settings','--effort'):
            self.assertIn(flag,called['args'])
        self.assertEqual(called['args'][called['args'].index('--print-timeout')+1],'10s')
        self.assertEqual((run/'输入/sample.txt').read_text(),'输入样本')
        self.assertTrue(rec['进程组已回收'])
        self.assertEqual(self.launch().returncode,3)

    def test_default_effort_omitted(self):
        result=self.launch()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        run=self.root/'交付/T/r1'
        self.assertNotIn('--effort',json.loads((run/'invocation.json').read_text())['args'])
        self.assertEqual(json.loads((run/'回执.json').read_text())['思考档位'],'默认')

    def test_bad_parameters_never_claim_round(self):
        for level,timeout in [('ultra','10'),('HIGH','10'),('high','0'),('high','-1')]:
            self.assertEqual(self.launch(level=level,timeout=timeout).returncode,2)
        self.assertFalse((self.root/'交付').exists())

    def test_missing_configured_cli_reports_remedy(self):
        self.cfg_path.write_text(json.dumps({'agy':{'path':str(self.base/'absent')}}))
        result=self.launch()
        self.assertEqual(result.returncode,2)
        self.assertIn('找不到 agy',result.stderr)
        self.assertFalse((self.root/'交付/T/r1').exists())
