"""B154/B159: only a leading declaration can select a registered conversation."""
from pathlib import Path
import json
import unittest
from unittest.mock import patch
from regression_support import board_fixture, card


class TakeoverTests(unittest.TestCase):
    def note_card(self, *notes, source='账本'):
        return {'数据源': source, '事件': [
            {'类型': '备注', '内容': {'内容': text}} for text in notes]}

    def owners(self, notes, projects, expected, warning=''):
        with board_fixture() as (b, base):
            task = card(b)
            events = [b.ledger.event('备注', task, 内容=note) for note in notes]
            events.append(b.ledger.event('卡住', task, 原因='等待业务输入'))
            with Path(b.LEDGER).open('a', encoding='utf-8') as stream:
                stream.write(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events))
            with patch.object(b, 'read_projects', return_value=projects), \
                 patch.object(b, 'release_dispatch_panel', return_value={}):
                row = next(x for x in b.build_state()['要你处理'] if x.get('任务') == task)
                detail = b.build_task(task)
            self.assertEqual(row['负责对话'], expected)
            self.assertEqual(detail['负责对话'], expected)
            self.assertEqual(detail['接手提示'], warning)
            self.assertIn(b.conversation_target(expected), row['怎么办'])
            self.assertEqual('接手对话名不在项目表' in row['怎么办'], bool(warning))

    def test_latest_leading_declaration_and_normal_notes(self):
        self.owners(['由 旧接手对话 临时接手', '由 新接手对话 临时接手，继续修复',
                     '一般进度备注'],
                    {'测试项目': '项目负责对话', '甲': '旧接手对话', '乙': '新接手对话'},
                    '新接手对话')

    def test_names_with_colons_spaces_and_literal_punctuation(self):
        for name in ('框架：修复对话', 'Framework: repair 对话', '新接手对话',
                     '「引号也是名称」', '甲，乙; Review?!'):
            with self.subTest(name=name):
                self.owners(['由 旧接手对话 临时接手', '由\t ' + name + ' \t临时接手，继续'],
                            {'测试项目': '默认对话', '接手项目': name}, name)

    def test_negations_quotes_and_reported_declarations_do_not_change_owner(self):
        notes = ['本轮不由新对话临时接手，仍由原对话负责',
                 '不由新对话临时接手', '不会由新对话临时接手', '无需由新对话临时接手',
                 '本轮由新对话临时接手', '进度同步；由新对话临时接手',
                 '“由新对话临时接手”', '他说：由新对话临时接手', ' 由新对话临时接手']
        with board_fixture() as (b, base):
            for note in notes:
                with self.subTest(note=note):
                    self.assertEqual(b.task_conversation(
                        self.note_card('由原对话临时接手', note), '默认对话'), '原对话')
        self.owners(['由原对话临时接手'] + notes,
                    {'测试项目': '默认对话', '原项目': '原对话', '新项目': '新对话'}, '原对话')

    def test_only_the_first_declaration_in_one_note_is_leading(self):
        self.owners(['由 原对话 临时接手；由 新对话 临时接手'],
                    {'测试项目': '默认对话', '原项目': '原对话', '新项目': '新对话'}, '原对话')

    def test_empty_incomplete_and_non_note_events(self):
        with board_fixture() as (b, base):
            for text in ('由 临时接手', '由\t临时接手', '等候临时接手', '由甲负责复核', '', None, 7):
                with self.subTest(text=text):
                    self.assertEqual(b.task_conversation(
                        self.note_card('由原对话临时接手', text), '默认对话'), '原对话')
            c = self.note_card('由原对话临时接手')
            c['事件'].append({'类型': '卡住', '内容': {'内容': '由新对话临时接手'}})
            self.assertEqual(b.task_conversation(c, '默认对话'), '原对话')
            self.assertEqual(b.task_conversation(self.note_card('由新对话临时接手', source='旧看板'),
                                                '默认对话'), '默认对话')
            self.assertEqual(b.task_conversation(None, '默认对话'), '默认对话')

    def test_unlisted_latest_name_is_used(self):
        # 临时接手的对话不一定是哪个项目的负责对话，名字不在项目表里也照常采用（取最后一条声明）
        self.owners(['由 原对话 临时接手', '由 未登记的新对话 临时接手'],
                    {'测试项目': '默认对话', '原项目': '原对话'},
                    '未登记的新对话')
        self.owners(['由 未登记的新对话 临时接手'], {}, '未登记的新对话')

    def test_marker_must_end_the_phrase(self):
        # 对话名里本身含"临时接手"、结尾后面跟括号说明、标记后紧跟文字（不算结尾）
        with board_fixture() as (b, base):
            cases = [("由 临时接手讨论组 临时接手", "临时接手讨论组"),
                     ("由 甲对话 临时接手（说明里又提到临时接手）", "甲对话"),
                     ("由 甲对话 临时接手，继续修复", "甲对话"),
                     ("由 甲对话 临时接手收卡", "默认对话"),
                     ("由 甲对话 临时接手\u3000继续", "甲对话"),
                     ("由 甲对话 临时接手……", "甲对话"),
                     ("由 甲对话 临时接手\r\n备注", "甲对话"),
                     ("由 甲对话 临时接手——见上", "甲对话"),
                     ("由 甲对话 临时接手“说明”", "甲对话")]
            for text, expected in cases:
                with self.subTest(text=text):
                    self.assertEqual(b.task_conversation(self.note_card(text), "默认对话"), expected)

    def test_no_takeover_keeps_project_owner(self):
        self.owners(['普通备注'], {'测试项目': '项目负责对话'}, '项目负责对话')
        self.owners([], {}, '未登记')


if __name__ == '__main__':
    unittest.main()
