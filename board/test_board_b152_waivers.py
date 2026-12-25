"""B152: exemptions belong in expandable health summary, decisions remain actionable."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from regression_support import board_fixture, card, run_js


def frontend(case, checks):
    # aw 复现的精简 PATH 不一定包含本机 Homebrew Node。
    path = os.pathsep.join([os.environ.get('PATH', ''),
                           '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin'])
    with patch.dict(os.environ, PATH=path):
        return run_js(case, checks)


class WaiverTests(unittest.TestCase):
    def test_waivers(self):
        warnings=['⚠️ 回执例外已说明：已复核（CL-20990101-01「测试」）','需要决定是否继续']
        with board_fixture() as (b,base), patch.object(b,'build_tasks',return_value=({},[])), patch.object(b,'release_dispatch_panel',return_value={}):
            b.HEALTH={'日审':{'问题':['真实问题'],'提醒':warnings,'核对卡数':1}}
            state=b.build_state()
            self.assertFalse(any(x['事情']=='回执例外已说明' for x in state['要你处理']),'B152: 已豁免仍要求处理')
            self.assertEqual([x['事情'] for x in state['要你处理']],['日审发现问题','待你决定'])
            self.assertEqual(state['健康']['日审']['已豁免'],warnings[:1])
            self.assertEqual(b.HEALTH['日审']['提醒'],warnings)
    def test_health_html(self):
        result=frontend('B152',r"""
renderHealth({日审:{核对卡数:1,问题:[],提醒:[],已豁免:['<img src=x onerror=alert(1)>'],豁免卡:['CL-20990101-01'],时间:1}});
assert(elements.health.innerHTML.includes('已豁免 1 张'));
assert(elements.health.innerHTML.includes('<details'));
assert(elements.health.innerHTML.includes('&lt;img'));
assert(!elements.health.innerHTML.includes('<img'));
""")
        self.assertEqual(result.returncode,0)

    def test_multiple_reasons_count_one_card(self):
        with board_fixture() as (b, base):
            task = card(b)
            def append(action, **fields):
                with Path(b.LEDGER).open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(b.ledger.event(action, task, **fields),
                                            ensure_ascii=False) + '\n')
            for rnd, reason in [('old-a', '旧轮回执丢失，交付已复核'),
                                ('old-b', '旧轮监督器报错，宿主已复核')]:
                run = Path(b.DELIVER)/task/rnd
                run.mkdir(parents=True)
                (run/'回执.json').write_text(json.dumps({
                    '任务编号': task, '轮次编号': rnd, '工人': 'codex',
                    '状态': '失败', '退出码': 125}), encoding='utf-8')
                append('备注', 内容='回执例外：' + reason, 轮次清单=[rnd])
            append('完成', 结论='通过', 摘要='两轮已复核')
            paths = SimpleNamespace(ledger=Path(b.LEDGER), deliver=Path(b.DELIVER))
            with patch.object(b.audit, 'Paths', return_value=paths), \
                 patch.object(b, 'release_dispatch_panel', return_value={}):
                b.refresh_health('audit')
                state = b.build_state()
            audit = state['健康']['日审']
            self.assertEqual(audit['核对卡数'], 1)
            self.assertEqual(audit['问题'], [])
            self.assertEqual(state['要你处理'], [])
            self.assertEqual(len(audit['已豁免']), 2)
            self.assertEqual(audit['豁免卡'], [task])
            result = frontend('B158-real-audit',
                              'renderHealth(' + json.dumps(state['健康']) + ');' + r'''
assert(elements.health.innerHTML.includes('<summary>已豁免 1 张</summary>'));
assert.strictEqual((elements.health.innerHTML.match(/<li>/g) || []).length, 2);
assert(elements.health.innerHTML.includes('旧轮回执丢失，交付已复核'));
assert(elements.health.innerHTML.includes('旧轮监督器报错，宿主已复核'));
''')
            self.assertEqual(result.returncode, 0)

    def test_distinct_cards_and_empty_waivers(self):
        result = frontend('B158-card-identity', r'''
const reasons = [
 '⚠️ 回执例外已说明：原因甲（CL-20990101-01「同名」；旧轮）',
 '⚠️ 回执例外已说明：原因乙（CL-20990101-01「同名」；另一轮）',
 '⚠️ 回执例外已说明：参见（CL-20990101-01「同名」）的处理（CL-20990101-02「同名」；旧轮）',
 '⚠️ 回执例外已说明：原因甲（CL-20990101-01-A「子卡」；旧轮）',
 '⚠️ 回执例外已说明：原因乙（CL-20990101-01-A「子卡」；另一轮）',
 '⚠️ 回执例外已说明：原因甲（CL-20990101-01-A2「子卡2」；旧轮）',
];
renderHealth({日审:{核对卡数:4,问题:[],提醒:[],已豁免:reasons,豁免卡:['CL-20990101-01','CL-20990101-02','CL-20990101-01-A','CL-20990101-01-A2'],时间:1}});
assert(elements.health.innerHTML.includes('<summary>已豁免 4 张</summary>'));
assert.strictEqual((elements.health.innerHTML.match(/<li>/g) || []).length, 6);
renderHealth({日审:{核对卡数:1,问题:[],提醒:[],已豁免:[],豁免卡:[],时间:1}});
assert(!elements.health.innerHTML.includes('<details'));
''')
        self.assertEqual(result.returncode, 0)

    def test_legacy_counts_notes_and_marks_old_format(self):
        result = frontend('B160-legacy', r'''
const reasons = ['同一提醒（CL-20990101-01「标题」）', '同一提醒（CL-20990101-01「标题」）'];
renderHealth({日审:{核对卡数:1,问题:[],提醒:[],已豁免:reasons,时间:1}});
assert(elements.health.innerHTML.includes('<summary>已豁免 2 条（旧格式）</summary>'));
assert.strictEqual((elements.health.innerHTML.match(/<li>/g) || []).length, 2);
renderHealth({日审:{核对卡数:0,问题:[],提醒:[],已豁免:[],时间:1}});
assert(!elements.health.innerHTML.includes('<details'));
''')
        self.assertEqual(result.returncode, 0)
        with board_fixture() as (b, base), patch.object(b, 'build_tasks', return_value=({}, [])), \
             patch.object(b, 'release_dispatch_panel', return_value={}):
            note = '⚠️ 回执例外已说明：重复说明'
            b.HEALTH = {'日审': {'问题': [], '提醒': [note, note], '核对卡数': 1}}
            report = b.build_state()['健康']['日审']
            self.assertNotIn('豁免卡', report)
            self.assertEqual(report['已豁免'], [note, note])

    def test_structured_ids_are_authoritative_and_escaped(self):
        result = frontend('B160-structured', r'''
const reasons = [
 '原因（CL-20990101-01「复审（CL-20990101-99「上一轮」）」）',
 '原因（CL-20990101-02「复审（CL-20990101-99「上一轮」）」）'];
renderHealth({日审:{问题:[],提醒:[],已豁免:reasons,
 豁免卡:['CL-20990101-01','CL-20990101-02','CL-20990101-01']}});
assert(elements.health.innerHTML.includes('<summary>已豁免 2 张</summary>'));
assert(elements.health.innerHTML.includes('<p>CL-20990101-01、CL-20990101-02</p>'));
assert.strictEqual((elements.health.innerHTML.match(/<li>/g) || []).length, 2);
renderHealth({日审:{问题:[],提醒:[],已豁免:reasons,豁免卡:[]}});
assert(!elements.health.innerHTML.includes('<details'));
renderHealth({日审:{问题:[],提醒:[],已豁免:[],豁免卡:['<img src=x>']}});
assert(elements.health.innerHTML.includes('已豁免 1 张'));
assert(elements.health.innerHTML.includes('&lt;img'));
assert(!elements.health.innerHTML.includes('<img'));
''')
        self.assertEqual(result.returncode, 0)

    def test_real_audit_title_references_do_not_merge_cards(self):
        with board_fixture() as (b, base):
            tasks = ['CL-20990101-01', 'CL-20990101-02']
            for task in tasks:
                events = [b.ledger.event('开卡', task, 标题='复审（CL-20990101-99「上一轮」）',
                                         项目='测试项目', 来源='CL', 派活人='替身', 父任务=''),
                          b.ledger.event('备注', task, 内容='回执例外：框架外完成', 轮次清单=[]),
                          b.ledger.event('完成', task, 结论='通过', 摘要='已核对')]
                with Path(b.LEDGER).open('a', encoding='utf-8') as stream:
                    stream.write(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events))
            paths = SimpleNamespace(ledger=Path(b.LEDGER), deliver=Path(b.DELIVER))
            with patch.object(b.audit, 'Paths', return_value=paths), \
                 patch.object(b, 'release_dispatch_panel', return_value={}):
                b.refresh_health('audit')
                state = b.build_state()
            self.assertEqual(state['健康']['日审']['豁免卡'], tasks)
            self.assertEqual(state['要你处理'], [])
            result = frontend('B160-real-audit', 'renderHealth(' + json.dumps(state['健康']) + ');' + r'''
assert(elements.health.innerHTML.includes('<summary>已豁免 2 张</summary>'));
assert.strictEqual((elements.health.innerHTML.match(/<li>/g) || []).length, 2);
''')
            self.assertEqual(result.returncode, 0)

if __name__=='__main__': unittest.main()
