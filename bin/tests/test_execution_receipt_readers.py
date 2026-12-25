"""B165：生产 finalize 回执由未修改的看板、日审读取；不启动服务。"""
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'board'))
from frclyo import audit, execution as ex
from regression_support import board_fixture, card


class CompletionReceiptReaderTests(unittest.TestCase):
    def test_new_failure_reasons_reach_board_and_fail_audit(self):
        with board_fixture() as (board, base):
            task = card(board)
            for index, (reason, expected) in enumerate((
                    ('length', '输出被截断（length）'),
                    ('tool-calls', '停在工具调用中途'),
                    (None, '缺少 step_finish'),
                    ('empty-final', '最后步骤结果为空'),
                    ('stop', ''))):
                rnd = 'r' + str(index + 1)
                run = Path(board.DELIVER) / task / rnd
                run.mkdir(parents=True)
                control = base / ('control-' + rnd)
                control.mkdir()
                ex.write_json(control / 'status.json', dict(rc=0, timed_out=False,
                              group_reaped=True, errors=[]))
                events = [dict(type='step_start'), dict(type='text', part=dict(text='partial or final result'))]
                if reason == 'empty-final':
                    events.extend([dict(type='step_finish', part=dict(reason='tool-calls')),
                                   dict(type='step_start'),
                                   dict(type='step_finish', part=dict(reason='stop'))])
                elif reason is not None:
                    events.append(dict(type='step_finish', part=dict(reason=reason)))
                (control / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
                (control / 'stderr.log').write_bytes(b'')
                (control / '代理.stdout').write_text('{"拒绝次数":0}\n')
                with mock.patch('frclyo.models.observe', return_value='unknown'):
                    rc = ex.finalize('opencode', run, control, task, rnd, 'fake/model', '',
                                     '2026-11-19T00:00:00Z', '2026-11-19T00:00:01Z', 'sha')
                self.assertEqual(rc, 1 if expected else 0)
                view = next(r for r in board.build_task(task, rnd)['轮次'] if r['轮次'] == rnd)
                self.assertEqual(view['状态'], 'failed' if expected else 'done')
                receipt = json.loads((control / 'receipt.json').read_text())
                self.assertEqual(view['回执'], receipt)
                if expected:
                    self.assertIn(expected, ' '.join(view['回执']['错误']))
                    # B167 不再把中间正文发布成结果；日审按原逻辑先报缺结果。
                    diagnostic = '没有结果.txt' if reason == 'empty-final' else '失败'
                    with self.assertRaisesRegex(audit.ReceiptEvidenceError, diagnostic):
                        audit._check_round(run, task, rnd)
                else:
                    audit._check_round(run, task, rnd)

    def test_legacy_receipts_without_errors_field_still_read(self):
        with board_fixture() as (board, base):
            task = card(board)
            for rnd, status in (('r1', '执行完成'), ('r2', '失败')):
                run = Path(board.DELIVER) / task / rnd
                run.mkdir(parents=True)
                body = b'legacy result\n'
                (run / '结果.txt').write_bytes(body)
                receipt = {'任务编号': task, '轮次编号': rnd, '工人': 'opencode',
                           '状态': status, '退出码': int(status == '失败'),
                           '结果sha256': hashlib.sha256(body).hexdigest()}
                ex.write_json(run / '回执.json', receipt)
                view = next(r for r in board.build_task(task, rnd)['轮次'] if r['轮次'] == rnd)
                self.assertEqual(view['回执'], receipt)
                self.assertEqual(view['状态'], 'done' if status == '执行完成' else 'failed')
                if status == '执行完成':
                    audit._check_round(run, task, rnd)
                else:
                    with self.assertRaisesRegex(audit.ReceiptEvidenceError, '失败'):
                        audit._check_round(run, task, rnd)


if __name__ == '__main__':
    unittest.main()
