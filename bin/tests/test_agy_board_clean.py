"""agy 回执贯通看板和私有目录清理；不启动看板服务或删除宿主资料。"""
import json
from pathlib import Path
import sys
from unittest import mock
from agy_support import AgyCase, BIN
from frclyo import clean, release
sys.path.insert(0,str(BIN.parent/'board'))
from regression_support import board_fixture, card, write_json, run_js


class AgyBoardCleanTests(AgyCase):
    def test_board_running_done_failed_and_receipt_details(self):
        with board_fixture() as (b,base):
            task=card(b)
            run=Path(b.DELIVER)/task/'r1'
            run.mkdir(parents=True)
            info={'工人':'agy','模型':'gemini-4-neon-low','档位':'默认','进程号':123,'开始':'2026-12-10T00:00:00Z'}
            write_json(run/'运行信息.json',info)
            with mock.patch.object(b,'proc_alive',return_value=True):
                self.assertEqual(b.load_round(task,'r1',str(run))['状态'],'running')
            receipt={'工人':'agy','模型':'gemini-4-neon-low','思考档位':'high','CLI版本':'1.5.18',
                'threadId':'fixture','工具调用数':3,'退出码':0,'状态':'执行完成','开始':info['开始'],
                '结束':'2026-12-10T00:00:01Z','用量':{'input_tokens':10,'output_tokens':3,'cached_input_tokens':2}}
            (run/'结果.txt').write_text('完成')
            for status,state in [('执行完成','done'),('失败','failed'),('超时','timeout')]:
                write_json(run/'回执.json',dict(receipt,状态=status))
                row=b.load_round(task,'r1',str(run))
                self.assertEqual((row['工人'],row['档位'],row['状态']),('agy','high',state))
                detail=b.build_task(task,'r1')['轮次'][0]
                self.assertEqual(detail['回执']['CLI版本'],'1.5.18')
                self.assertEqual(detail['用量']['缓存读取'],2)
            self.assertEqual(b.dispatch_tokens(receipt),13)
            self.assertTrue(any(worker=='agy' for signature,worker in b.receipt_snapshot().values()))
            # agy 回执更新只刷新轮次，不触发 Codex 或余额健康通道。
            monitor=b.HealthMonitor()
            monitor.seen={}
            monitor.poll_receipts()
            self.assertTrue(all(not event.is_set() for event in monitor.events.values()))
            self.assertTrue(b.build_state()['最近完成'][0]['订阅'])

    def test_frontend_renders_subscription_for_agy(self):
        # 运行现有真实 JS 渲染函数，不用字符串匹配假装验证界面。
        result=run_js('agy 订阅费用', '''
assert.strictEqual(WORKER.agy, 'agy');
S.open={task:'T',round:'r1',tab:'receipt'};
S.detail={任务:'T',标题:'测试',项目:'测试',结论:'待验收',结论级别:'gray',当前轮次:'r1',轮次:[{
轮次:'r1',状态:'done',工人:'agy',模型:'gemini-4-neon-low',档位:'high',时间线:[],文件:[],回执:{CLI版本:'1.5.18'},费用:null}]};
renderDrawer();
assert.ok(elements.dh.innerHTML.includes('订阅额度'));
assert.ok(elements.dh.innerHTML.includes('agy'));
''')
        self.assertEqual(result.returncode,0,result.stderr)

    def test_clean_only_agy_tmp_and_control(self):
        run=self.root/'交付/T/r1'
        run.mkdir(parents=True)
        control=self.root/'运行时/控制/agy/T/r1'
        control.mkdir(parents=True)
        write_json(run/'运行信息.json',{'工人':'agy','进程号':999999})
        write_json(control/'status.json',{'group_reaped':True})
        write_json(control/'receipt.json',{'工人':'agy','任务编号':'T','轮次编号':'r1',
                   '进程组已回收':True,'结束':'2026-12-10T00:00:00Z'})
        with mock.patch.object(clean,'dead_pid',return_value=True):
            paths=clean.round_paths(self.root,'T','r1',2000000000)
        self.assertEqual(paths,[(run/'.tmp','dir'),(control,'dir')])
        with mock.patch.object(clean.isolation,'codex_tmp',side_effect=AssertionError('agy 不应推导 Codex 目录')):
            clean.uninstall_external(self.root)

    def test_legacy_missing_info_keeps_external_cleanup_checks(self):
        # 旧轮无运行信息时仍走原布局；不能因识别 agy 新增文件依赖。
        run=self.root/'交付/T/r1'
        run.mkdir(parents=True)
        with mock.patch.object(clean.isolation,'codex_tmp',return_value=run/'.codex-tmp') as codex, \
                mock.patch.object(clean.isolation,'round_tmp',return_value=run/'.old-tmp') as old:
            clean.uninstall_external(self.root)
        codex.assert_called_once()
        old.assert_called_once()

    def test_release_regex_and_worker_usage_accept_agy(self):
        self.assertTrue(release.WORKER.search('bash agy-worker.sh T r1'))
        users=self.root/'运行时/发布/users'
        users.mkdir(parents=True)
        write_json(users/'worker.json',{'version':'a'*40,'worker':'agy','pid':123,'task':'T','round':'r1','process_started_at':'fixture'})
        with mock.patch.object(release,'process_identity',return_value='fixture'):
            rows=release.worker_usage(self.root)
        self.assertEqual(rows[0]['worker'],'agy')
        self.assertTrue(rows[0]['active'])
