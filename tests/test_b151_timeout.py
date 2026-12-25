"""B151: exercise verifier CLI scheduling and actual timeout diagnostics."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('verify_b151',ROOT/'tests/host/verify_all.py')
v=importlib.util.module_from_spec(spec); spec.loader.exec_module(v)
class TimeoutTests(unittest.TestCase):
    def test_default_and_override(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            for index,args in enumerate(([],['--timeout','77'])):
                seen=[]
                def check(name,command,kind,directory,timeout):
                    seen.append((name,timeout))
                    return dict(name=name,status='通过',seconds=0,reason='')
                with patch.object(v,'plan',return_value=[('离线测试',[],'exit'),('其他',[],'exit')]), patch.object(v,'run_check',side_effect=check), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(v.main(['--output',str(Path(tmp)/str(index))]+args),0)
                self.assertEqual(seen,[('离线测试',1200 if not args else 77),('其他',600 if not args else 77)],'B151: 离线测试仍只有 600 秒')
    def test_timeout_hint(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ['TMPDIR']).resolve()) as tmp:
            row=v.run_check('离线测试',[sys.executable,'-B','-c','import time;time.sleep(5)'],'exit',Path(tmp).resolve()/'out',0.1)
            self.assertIn('可能是机器忙',row['reason'])
            self.assertIn('--timeout',row['reason'])
if __name__=='__main__': unittest.main()
