"""Windows / POSIX 都能直接运行。只读写临时目录，使用真实子进程争用锁。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
from frclyo import config, ledger


class PortableLedgerTests(unittest.TestCase):
    def setUp(self):
        # 显式覆盖配置，连首次运行回退到用户旧配置的可能也排除。
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "任务组 空格"
        self.book = self.root / "账本.jsonl"
        self.cfg = self.root / "配置/config.json"
        env = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                         FRCLYO_HOME=str(self.root), FRCLYO_CONFIG=str(self.cfg))
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args, ok=True):
        # 直接调用 Python 入口，不依赖 bash 或当前工作目录，也不继承用户 Python 路径。
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", str(BIN / "aw"), *args],
                                cwd=self.home, capture_output=True, encoding="utf-8", timeout=60)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
        return result.stdout.strip()

    def new(self, number=0):
        return self.cli("ledger", "new", "--来源", "ZZ", "--项目", "中文项目",
                        "--标题", "并发验收 %d" % number)

    def test_english_options_share_the_same_record(self):
        task = self.cli("ledger", "new", "--source", "ZZ", "--project", "Demo 项目",
                        "--title", "Sample title", "--owner", "QA")
        card = ledger.fold(ledger.read_events(self.book))[task]
        self.assertEqual((card["来源"], card["项目"], card["标题"], card["派活人"]),
                         ("ZZ", "Demo 项目", "Sample title", "QA"))
        self.cli("ledger", "new", "--source", "bad", "--project", "Demo", "--title", "bad", ok=False)
        self.assertEqual(len(ledger.read_events(self.book)), 1)

    def test_status_reopen_and_strict_claim(self):
        # 空账本只读不创建根目录。严格领轮不能无卡派活、跳过阻塞或重开已验收的卡。
        self.cli("ledger", "list", "--在途")
        self.assertFalse(self.root.exists())
        task = self.new()
        delivery = self.root / "交付"
        run = delivery / task / "r1"
        with self.assertRaises(ledger.LedgerError):
            ledger.claim_round(delivery / (task + "-A") / "r1", require_active=True)
        self.cli("账本", "卡住", task, "等待回答")
        self.assertIn("等待回答", self.cli("ledger", "list", "--在途"))
        with self.assertRaises(ledger.LedgerError):
            ledger.claim_round(run, require_active=True)
        self.assertFalse(run.exists())
        self.cli("ledger", "unblock", task)
        ledger.claim_round(run, require_active=True)
        with self.assertRaises(FileExistsError):
            ledger.claim_round(run, require_active=True)
        self.assertEqual(self.cli("ledger", "next-round", task), "r2")
        self.cli("ledger", "done", task, "--结论", "通过")
        next_run = run.parent / "r2"
        with self.assertRaises(ledger.LedgerError):
            ledger.claim_round(next_run, require_active=True)
        self.assertFalse(next_run.exists())
        self.assertIn("[完成]", self.cli("ledger", "show", task))
        # 原有允许显式重开的接口保留独立语义。
        ledger.claim_round(next_run)
        self.assertIn("[开卡]", self.cli("ledger", "show", task))

    def test_concurrent_ledger_and_changelog(self):
        # 同一轮多个解释器争用两种独立的锁，核对实际事件与 stdout 分配结果。
        with ThreadPoolExecutor(max_workers=6) as pool:
            tasks = list(pool.map(self.new, range(6)))
            entries = list(pool.map(lambda i: self.cli("台账", "追加", "--改动", "测试 %d" % i,
                                                        "--撤销", "恢复原件"), range(6)))
        self.assertEqual(len(set(tasks)), 6)
        self.assertEqual(set(tasks), set(ledger.fold(ledger.read_events(self.book))))
        self.assertEqual(sorted(map(int, entries)), list(range(1, 7)))
        self.assertNotIn(b"\r", self.book.read_bytes())
        self.assertFalse((self.root / ".账本.lock").exists())
        self.assertEqual((self.root / "台账/改动台账.md").read_text(encoding="utf-8").count("恢复原件"), 6)

    def test_reader_waits_for_writer_even_on_empty_guard(self):
        # 故意把零字节的辅助锁文件锁住。写者释放前，读者不得进入临界区。
        self.root.mkdir()
        code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "from frclyo import ledger; Path('ready').touch(); "
                "print(ledger.read_events(sys.argv[2]))")
        child = None
        try:
            with ledger.guard(self.book, write=True):
                child = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(BIN), str(self.book)],
                                         cwd=self.home, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 15
                while not (self.home / "ready").exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((self.home / "ready").exists())
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.3)
            out, err = child.communicate(timeout=15)
            self.assertEqual(child.returncode, 0, err)
            self.assertEqual(out.strip(), b"[]")
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate()

    def test_config_and_new_card_never_overwrite(self):
        config.init_default({"board_port": 9876})
        self.assertEqual(config.init_default({"board_port": 9877})["board_port"], 9876)
        config.save(config.load())
        self.assertEqual(config.load()["board_port"], 9876)
        task = self.new()
        target = self.root / "任务卡" / (task + "-r1.txt")
        self.assertEqual(Path(self.cli("card", "new", "fix", task)), target)
        first = target.read_bytes()
        self.assertIn("中文项目", first.decode("utf-8"))
        self.assertNotIn(b"\r", first)
        self.cli("卡", "新建", "修复", task, "--标题", "替换", ok=False)
        self.assertEqual(target.read_bytes(), first)
        self.assertFalse(list(target.parent.glob(".card-*")))

    def test_damaged_ledger_is_not_overwritten(self):
        task = self.new()
        damaged = self.book.read_bytes().rstrip(b"\n")
        self.book.write_bytes(damaged)
        self.cli("ledger", "note", task, "不能追加", ok=False)
        self.assertEqual(self.book.read_bytes(), damaged)

    def test_reject_windows_device_paths_before_io(self):
        # 在所有平台用纯路径解析器验证，绝不向 UNC 路径发起网络访问。
        self.assertEqual(config._windows_parts(r"C:\本机 工作\空目录")[-1], "空目录")
        for value in (r"\\server\share\test", r"\\?\C:\data", r"\\.\PhysicalDrive0",
                      r"C:relative", r"\relative", r"C:\data\..\test", r"C:\data:stream",
                      r"C:\Data.\x", r"C:\Data \x", r"C:\NUL.txt", r"C:\CoM1", r"C:\lpt².log"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config._windows_parts(value)

    def test_windows_ledger_hard_link(self):
        # Windows 的追加目标拒绝多链接。POSIX 继续沿用原有路径策略和发布方式。
        self.root.mkdir()
        other = self.home / "其他文件"
        other.touch()
        os.link(other, self.book)
        if os.name == "nt":
            self.cli("ledger", "new", "--来源", "ZZ", "--项目", "项目", "--标题", "拒绝", ok=False)
            self.assertEqual(other.read_bytes(), b"")
        else:
            self.assertEqual(config.check_local_path(self.book), self.book)

    def test_data_directory_link_is_rejected(self):
        # Windows 用 NTFS 的目录联接，无需开发者模式或管理员创建符号链接的权限。
        self.root.mkdir()
        other = self.home / "外部"
        other.mkdir()
        trap = self.root / "交付"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "交付", r"..\外部"],
                           cwd=self.root, capture_output=True, check=True, timeout=10)
        else:
            trap.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            config.ensure_layout()
        self.assertEqual(list(other.iterdir()), [])
        self.assertFalse(self.book.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
