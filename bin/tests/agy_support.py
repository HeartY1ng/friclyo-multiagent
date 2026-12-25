"""agy 离线夹具：临时数据根和假 HOME，不读取宿主账号或调用真实 CLI。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from frclyo import config, execution
FIXTURES = Path(__file__).parent / 'fixtures/agy'


class AgyCase(unittest.TestCase):
    def setUp(self):
        # 测试临时位置沿用入口 TMPDIR；所有配置由本例生成。
        self.temp = tempfile.TemporaryDirectory(prefix='agy-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / 'data'
        self.home = self.base / 'home'
        self.home.mkdir()
        self.root.mkdir()
        self.cfg_path = self.base / 'config.json'
        self.cfg_path.write_text('{}')
        patch = mock.patch.dict(os.environ, HOME=str(self.home), FRCLYO_HOME=str(self.root),
                                FRCLYO_CONFIG=str(self.cfg_path), CODEX_HOME=str(self.home / '.codex'))
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = config.load()

    def script(self, name, source):
        # 假 CLI 是短命本地 Python，只响应测试输入。
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!' + sys.executable + '\n' + source)
        path.chmod(0o700)
        return path

    def finish(self, data, rc=0, timed_out=False, reaped=True, level=''):
        # 每次复用文件仅为测试不同协议；生产入口仍独占轮次。
        run = self.root / '交付/T/r1'
        control = self.root / '运行时/控制/agy/T/r1'
        run.mkdir(parents=True, exist_ok=True)
        control.mkdir(parents=True, exist_ok=True)
        (control / 'events.jsonl').write_bytes(data)
        (control / 'stderr.log').write_bytes(b'')
        execution.write_json(control / 'status.json', dict(rc=rc, timed_out=timed_out,
                             group_reaped=reaped, errors=[]))
        result = execution.finalize('agy', run, control, 'T', 'r1', 'gemini-4-neon-low', level,
            '2026-12-10T00:00:00Z', '2026-12-10T00:00:01Z', 'rule-hash', '1.5.18')
        return result, json.loads((run / '回执.json').read_text()), run
