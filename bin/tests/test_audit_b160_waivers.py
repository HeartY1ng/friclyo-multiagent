"""B160: collect identities at the point a receipt exception produces a warning."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_audit_receipts import ReceiptCase, audit, ledger


class StructuredWaiverTests(ReceiptCase):
    def append(self, *events):
        with ledger.LedgerLock(self.paths.ledger) as lock:
            lock.append(events)

    def test_no_round_warning_and_cli_text_unchanged(self):
        self.card(['回执例外：宿主已验收'])
        warning = '⚠️ 回执例外已说明：宿主已验收（%s「证据测试」；没有交付轮次，也没有回执）' % self.task
        report = audit.check()
        self.assertEqual(report['豁免卡'], [self.task])
        self.assertEqual(report['问题'], [])
        self.assertEqual(report['提醒'], [warning])
        self.assertEqual(report['核对卡数'], 1)
        self.assertEqual(self.report(), ([warning, '已核对完成卡 1 张，问题 0 个'], 0))

    def test_multi_reason_card_once_and_uncovered_round_still_a_problem(self):
        self.card(done=False)
        for name, reason in [('old-a', '原因甲'), ('old-b', '原因乙')]:
            self.delivery(name, '失败')
            self.append(ledger.event('备注', self.task, 内容='回执例外：' + reason, 轮次清单=[name]))
        self.delivery('new-round', '失败')
        self.append(ledger.event('完成', self.task, 结论='通过', 摘要=''))
        report = audit.check()
        self.assertEqual(report['豁免卡'], [self.task])
        self.assertEqual(len(report['提醒']), 2)
        self.assertEqual(len(report['问题']), 1)
        self.assertIn('new-round（', report['问题'][0])
        self.assertEqual(self.report()[0][:-1], report['提醒'] + report['问题'])

    def test_distinct_cards_with_same_title_reference(self):
        tasks = [self.task, self.task + '-A', 'CL-20000101-02']
        for task in tasks:
            self.append(ledger.event('开卡', task, 标题='复审（CL-19990101-99「上一轮」）',
                                     项目='测试', 来源='CL', 派活人='', 父任务=''),
                        ledger.event('备注', task, 内容='回执例外：参见 CL-19990101-99', 轮次清单=[]),
                        ledger.event('完成', task, 结论='通过', 摘要=''))
        report = audit.check()
        self.assertEqual(report['豁免卡'], tasks)
        self.assertEqual(len(report['提醒']), 3)
        self.assertEqual(report['问题'], [])

    def test_registered_exception_with_good_evidence_is_not_counted(self):
        self.card(['回执例外：历史记录'])
        self.delivery('r1')
        report = audit.check()
        self.assertEqual(report['豁免卡'], [])
        self.assertEqual(report['提醒'], [])
        self.assertEqual(report['问题'], [])

    def test_unfinished_child_is_not_waived(self):
        self.card(['回执例外：历史记录'])
        self.append(ledger.event('开卡', self.task + '-A', 标题='子卡', 项目='测试',
                                 来源='CL', 派活人='', 父任务=self.task))
        report = audit.check()
        self.assertEqual(report['豁免卡'], [])
        self.assertEqual(report['提醒'], [])
        self.assertIn('子卡尚未收卡', report['问题'][0])

    def test_sidecar_and_unrelated_warning_keep_original_messages(self):
        self.card()
        ledger.append_receipt_exception(self.paths.ledger, self.task, '宿主核对')
        with ledger.receipt_exception_path(self.paths.ledger).open('a') as stream:
            stream.write('bad json\n')
        report = audit.check()
        self.assertEqual(report['豁免卡'], [self.task])
        self.assertEqual(len(report['提醒']), 2)
        self.assertIn('已跳过', report['提醒'][0])
        self.assertEqual(report['提醒'], self.report()[0][:-1])

    def test_read_failure_and_empty_ledger_have_empty_list(self):
        with patch.object(audit, 'Paths', side_effect=ledger.LedgerError('测试错误')):
            report = audit.check()
        self.assertEqual(report['豁免卡'], [])
        self.assertEqual(report['问题'], ['自述与证据核对失败：测试错误'])
        self.assertEqual(report['提醒'], [])
        self.assertEqual(audit.check()['豁免卡'], [])


if __name__ == '__main__':
    unittest.main()
