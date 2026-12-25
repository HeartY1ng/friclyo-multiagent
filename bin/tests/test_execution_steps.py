"""B167：最后 stop 只能使用本步骤正文，边界或归属矛盾必须保守失败。"""
import json
from pathlib import Path
import unittest
import test_execution as support


def event(kind, mid=None, **part):
    if mid is not None:
        part['messageID'] = mid
    return dict(type=kind, part=part)


def step(text=None, reason='stop', mid=None):
    return ([event('step_start', mid)] +
            ([] if text is None else [event('text', mid, text=text)]) +
            [event('step_finish', mid, reason=reason)])


class FinalStepTests(unittest.TestCase):
    def finish(self, events, result=None):
        raw = b''.join((json.dumps(e) + '\n').encode() for e in events)
        rc, receipt, _, writes, _ = support.PostprocessingTests().finalize(
            'opencode', result=result, events=raw)
        return rc, receipt, writes

    def reject(self, events, reason, result=None):
        rc, receipt, writes = self.finish(events, result)
        self.assertEqual((rc, receipt['状态']), (1, '失败'))
        self.assertEqual(receipt['模型可用性'], 'unknown')
        self.assertIn(reason, ' '.join(receipt['错误']))
        return receipt, writes

    def test_empty_final_step_cannot_reuse_intermediate_text_or_worker_file(self):
        for ids in ((None, None), ('a', 'b'), ('a', 'a')):
            for pre in (None, b'old worker file'):
                with self.subTest(ids=ids, pre=pre):
                    _, writes = self.reject(step('plan', 'tool-calls', ids[0]) +
                                            step(None, 'stop', ids[1]), '结果为空', pre)
                    self.assertNotIn(Path('/virtual/run/结果.txt'), writes)

    def test_stop_without_event_text_rejects_preexisting_result(self):
        _, writes = self.reject(step(), '结果为空', b'prewritten result')
        self.assertNotIn(Path('/virtual/run/结果.txt'), writes)

    def test_current_step_only_supplies_final_result(self):
        for ids in ((None, None), ('a', 'b'), ('a', 'a')):
            with self.subTest(ids=ids):
                rc, receipt, writes = self.finish(step('plan', 'tool-calls', ids[0]) +
                                                 step(' final ', 'stop', ids[1]), b'worker file')
                self.assertEqual((rc, receipt['状态'], receipt['错误']), (0, '执行完成', []))
                self.assertEqual(writes[Path('/virtual/run/结果.txt')], b'final\n')

    def test_missing_or_overlapping_boundaries_never_recover(self):
        malformed = (
            [event('text', text='orphan')],
            [event('step_finish', reason='tool-calls')],
            [event('tool_use')],
            [event('step_start')],
            step('old') + [event('step_finish', reason='stop')],
        )
        for prefix in malformed:
            with self.subTest(prefix=prefix):
                _, writes = self.reject(prefix + step('final'), '步骤边界')
                self.assertNotIn(Path('/virtual/run/结果.txt'), writes)
        self.reject([event('text', text='orphan'), event('step_finish', reason='stop')], '步骤边界')
        self.reject(step('old', 'tool-calls') + [event('step_finish', reason='stop')], '步骤边界')

    def test_post_finish_activity_invalidates_stop(self):
        for activity in (event('step_start'), event('text', text='late'), event('tool_use')):
            with self.subTest(activity=activity):
                self.reject(step('final') + [activity], '未收尾')

    def test_message_id_conflicts_in_start_text_tool_and_finish(self):
        good = [event('step_start', 'a'), event('text', 'a', text='final'),
                event('tool_use', 'a'), event('step_finish', 'a', reason='stop')]
        for index in range(len(good)):
            for location in ('part', 'top'):
                with self.subTest(index=index, location=location):
                    events = json.loads(json.dumps(good))
                    target = events[index]['part'] if location == 'part' else events[index]
                    target['messageID'] = 'conflict'
                    _, writes = self.reject(events, 'messageID')
                    self.assertNotIn(Path('/virtual/run/结果.txt'), writes)

    def test_late_text_or_finish_from_previous_step_cannot_be_final(self):
        for kind in ('text', 'step_finish'):
            with self.subTest(kind=kind):
                events = step('plan', 'tool-calls', 'a') + [event('step_start', 'b')]
                if kind == 'text':
                    events += [event('text', 'a', text='late'), event('step_finish', 'b', reason='stop')]
                else:
                    events += [event('text', 'b', text='final'), event('step_finish', 'a', reason='stop')]
                self.reject(events, 'messageID')

    def test_optional_ids_are_checked_where_present(self):
        for ids in ((None, None, None), ('a', None, 'a'), (None, 'a', 'a'),
                    ('a', 'a', None), (None, 'a', None)):
            with self.subTest(ids=ids):
                events = [event('step_start', ids[0]), event('text', ids[1], text='final'),
                          event('step_finish', ids[2], reason='stop')]
                self.assertEqual(self.finish(events)[0], 0)
        self.reject([event('step_start'), event('text', 'a', text='final'),
                     event('step_finish', 'b', reason='stop')], 'messageID')

    def test_invalid_ids_and_parts_fail_without_crashing(self):
        for invalid in (None, '', '  ', 1, [], {}, True):
            for index in range(3):
                with self.subTest(invalid=invalid, index=index):
                    events = step('final')
                    events[index]['part']['messageID'] = invalid
                    self.reject(events, 'messageID')
        for invalid in (None, '', [], 1, 'bad'):
            for index in range(3):
                with self.subTest(invalid=invalid, index=index):
                    events = step('final')
                    events[index]['part'] = invalid
                    self.reject(events, 'part 无效')

    def test_invalid_or_blank_last_text_never_reuses_earlier_text(self):
        for text in ('', ' \t\n\u3000'):
            events = [event('step_start'), event('text', text='earlier'),
                      event('text', text=text), event('step_finish', reason='stop')]
            _, writes = self.reject(events, '结果为空', b'old file')
            self.assertEqual(writes[Path('/virtual/run/结果.txt')], b'\n')
        for invalid in (None, 3, [], {}):
            events = [event('step_start'), event('text', text='earlier'),
                      event('text', text=invalid), event('step_finish', reason='stop')]
            _, writes = self.reject(events, '正文无效')
            self.assertNotIn(Path('/virtual/run/结果.txt'), writes)

    def test_intermediate_limit_quote_does_not_contaminate_final_step(self):
        events = step('已达到本代理的最大步骤限制', 'tool-calls') + step('final')
        self.assertEqual(self.finish(events)[0], 0)

    def test_error_events_keep_existing_empty_part_handling(self):
        # 步骤 part 的严格校验不能使独立 error 事件被忽略。
        for part in (None, {}, [], '', 0, False):
            with self.subTest(part=part):
                error = dict(type='error', part=part, error={'name': 'APIError'})
                self.reject(step('final') + [error], 'APIError')

    def test_usage_and_tool_counts_do_not_depend_on_text_acceptance(self):
        events = [event('step_start', 'a'), event('text', 'a', text='plan'),
                  event('tool_use', 'a'), event('step_finish', 'a', reason='tool-calls',
                                              tokens={'input': 2, 'cache': {'read': 3}}),
                  event('step_start', 'b'), event('step_finish', 'b', reason='stop',
                                              tokens={'output': 4, 'cache': {'write': 5}})]
        receipt, _ = self.reject(events, '结果为空')
        self.assertEqual(receipt['工具调用数'], 1)
        self.assertEqual(receipt['用量'], {'input': 2, 'output': 4,
                                          'cached_input_tokens': 3, 'cache_write_input_tokens': 5})


if __name__ == '__main__':
    unittest.main()
