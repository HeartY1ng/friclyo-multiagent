"""Network failures remain actionable and preserve ordinary round behavior."""
from pathlib import Path
import unittest
from unittest.mock import patch
from regression_support import board_fixture,card,write_json
class NetworkBoardTests(unittest.TestCase):
    def test_network_hint_and_ordinary_failures(self):
        with board_fixture() as (b,base):
            task=card(b); run=Path(b.DELIVER)/task/'r1';run.mkdir(parents=True)
            with patch.object(b,'release_dispatch_panel',return_value={}):
                receipt={'工人':'codex','状态':'失败','退出码':125,'开始':'2026-11-03T00:00:00Z','结束':'2026-11-03T00:01:00Z','错误':['网络中断：持续断网超过 600 秒']}
                for errors,expected in ((receipt['错误'],'工人网络中断'),([], '工人失败，还没人处理')):
                    receipt['错误']=errors;write_json(run/'回执.json',receipt)
                    with patch.object(b,'now',return_value=b.parse_iso('2026-11-03T01:00:00Z')):
                        state=b.build_state()
                    row=next(x for x in state['要你处理'] if x.get('任务')==task)
                    self.assertEqual(row['事情'],expected)
                    if errors: self.assertIn('交付可能已写好，可复查或重派',row['怎么办'])
                (run/'回执.json').unlink()
                write_json(run/'运行信息.json',{'工人':'codex','进程号':1})
                self.assertFalse(b.load_round(task,'r1',str(run))['网络中断'])
if __name__=='__main__': unittest.main()
