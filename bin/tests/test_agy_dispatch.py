"""agy 预检与同批串行：沿用短命假工人，不调用真实模型或额度服务。"""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock
import test_dispatch as support
from agy_support import FIXTURES
from frclyo import dispatch, models


class AgyDispatchTests(unittest.TestCase):
    # 复用造账本和假工人的帮助方法，不重复继承整套旧工人测试。
    job = support.DispatchTests.job
    run_jobs = support.DispatchTests.run_jobs
    rows = support.DispatchTests.rows
    events = support.DispatchTests.events

    def setUp(self):
        support.DispatchTests.setUp(self)
        worker = self.fakebin/'agy-worker.sh'
        worker.write_text('#!'+sys.executable+'\n'+support.WORKER)
        worker.chmod(0o700)
        cli = self.fakebin/'agy'
        cli.write_text('#!'+sys.executable+'\nimport sys\nprint("1.5.18" if "--version" in sys.argv else '+repr((FIXTURES/'models.txt').read_text())+')\n')
        cli.chmod(0o700)

    def agy(self, **options):
        return self.job('agy', 'gemini-4-neon-low', **options)

    def test_legal_default_all_efforts_and_claude(self):
        # agy 默认档位可省略，Claude 模型按实测清单放行。
        jobs = [dict(self.agy(), 档位=level) for level in models.AGY_LEVELS]
        implicit = self.agy()
        implicit.pop('档位')
        jobs += [implicit, dict(self.agy(), 模型='claude-opus-5-5-high')]
        with mock.patch.object(models, 'agy_catalog', wraps=models.agy_catalog) as catalog:
            validated, errors = dispatch.validate_queue(jobs, self.cfg)
        self.assertEqual(errors, [])
        self.assertEqual(len(validated), len(jobs))
        self.assertEqual(validated[-2]['档位'], '')
        catalog.assert_called_once()

    def test_bad_model_bad_effort_and_enabled_switches_reject_whole_batch(self):
        variants = [{'模型':'not-listed'}, {'档位':'ultra'}, {'档位':'HIGH'}]
        variants += [{key:1} for key in dispatch.SWITCHES]
        for changes in variants:
            with self.subTest(changes=changes):
                job = dict(self.agy(), **changes)
                self.assertEqual(self.run_jobs([self.agy(),job],'--试跑'),2)
                self.assertIn('第 2 项', self.stderr.getvalue())
                self.assertEqual(self.events(), [])

    def test_unreadable_catalog_warns_but_effort_still_checked(self):
        with mock.patch.object(models,'agy_catalog',side_effect=ValueError('fixture')), \
                contextlib.redirect_stderr(io.StringIO()) as warning:
            _, errors = dispatch.validate_queue([dict(self.agy(),模型='future-model')], self.cfg)
            _, bad = dispatch.validate_queue([dict(self.agy(),档位='ultra')], self.cfg)
        self.assertEqual(errors, [])
        self.assertIn('警告', warning.getvalue())
        self.assertTrue(any('agy 档位' in item for item in bad))

    def test_serial_and_never_queries_codex_quota(self):
        jobs = [self.agy(delay=.12), self.agy(delay=.12)]
        rc = self.run_jobs(jobs,'--并行','3','--额度上限','1',
                           quota=lambda cfg:self.fail('agy 不得查询 Codex 额度'))
        self.assertEqual(rc,0,self.stderr.getvalue()+self.stdout.getvalue())
        self.assertEqual([e['kind'] for e in self.events()], ['start','end','start','end'])
        self.assertTrue(all(r['状态']=='完成' for r in self.rows()))

    def test_command_and_tokens(self):
        validated, errors = dispatch.validate_queue([self.agy()],self.cfg)
        self.assertEqual(errors,[])
        command, _ = dispatch.worker_command(validated[0])
        self.assertTrue(command[0].endswith('/agy-worker.sh'))
        self.assertEqual(command[-2:],['high','10'])
        self.assertEqual(dispatch.token_count({'工人':'agy','用量':{'input_tokens':10,'output_tokens':3,
                         'cached_input_tokens':7,'reasoning_output_tokens':2}}),13)
