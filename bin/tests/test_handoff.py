"""接手 v1 的公开 CLI 契约。只用合成数据和临时复制的 bin/aw。"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ALIASES = ("接手", "handoff")
STATES = {"pending", "running", "review", "blocked", "reopened", "verify",
          "done", "abandoned"}
FIRST = "CL-20030405-01"
SECOND = "CX-20030405-02"
THIRD = "YX-20030405-03"
CHINESE = r"[\u3400-\u9fff]"
# 仅用于合成材料。检查两个输出流，以及 JSON 反转义后的内容和扩展字段。
CHAT_ID = "12345678-1234-4123-8123-123456789abc"
PRIVATE = ("私页落款", "示例口令", "暗记花窗", "仅供内阅", "未刊底稿", "长文尾签",
           "原文星砂", "坏行原字", "错参标识", "CHAT_CANARY",
           CHAT_ID, "COMMAND_CANARY", "PATH_CANARY", "PROMPT_CANARY")


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False) + "\n"
    path.write_text(content, encoding="utf-8")


def snapshot(base):
    """包含目录时间和文件指纹，捕捉临时建锁后删除、覆盖同内容等副作用。"""
    result = {}
    for path in [base, *base.rglob("*")]:
        info = path.lstat()
        digest = (hashlib.sha256(path.read_bytes()).hexdigest()
                  if stat.S_ISREG(info.st_mode) else None)
        result[str(path.relative_to(base))] = (
            info.st_mode, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, digest)
    return result


def reject_constant(value):
    raise ValueError("非 JSON 数值 " + value)


class HandoffCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = Path(os.environ["TMPDIR"]).resolve(strict=True)
        temp = tempfile.TemporaryDirectory(dir=parent, prefix="handoff-test-")
        cls.addClassCleanup(temp.cleanup)
        cls.work = Path(temp.name).resolve()
        src = Path(__file__).resolve().parents[1]
        target = cls.work / "framework" / "bin"
        target.mkdir(parents=True)
        cls.aw = target / "aw"
        shutil.copy2(src / "aw", cls.aw)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(src / "frclyo", target / "frclyo", ignore=ignore)
        # 接手从框架根的 board/taskboard 导入只读模块及其依赖。
        shutil.copytree(src.parent / "board/taskboard", target.parent / "board/taskboard",
                        ignore=ignore)

    def setUp(self):
        case = tempfile.TemporaryDirectory(dir=self.work, prefix="case-")
        self.addCleanup(case.cleanup)
        self.case = Path(case.name)
        self.home = self.case / "合成工作区"
        self.book = self.home / "账本.jsonl"
        self.env = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "TMPDIR": os.environ["TMPDIR"], "HOME": os.environ["HOME"],
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1", "FRCLYO_LAUNCHD_DRY_RUN": "1",
            "FRCLYO_HOME": str(self.home),
            # 也隔离配置回退。空根测试不预建配置目录或文件。
            "FRCLYO_CONFIG": str(self.home / "配置/config.json"),
        }
        self.seq = 0

    def event(self, task, action, **fields):
        self.seq += 1
        row = dict(时间="2003-04-05T10:%02d:00Z" % self.seq,
                   动作=action, 任务=task, **fields)
        self.home.mkdir(exist_ok=True)
        with self.book.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def open_card(self, task, **fields):
        row = dict(项目="浮叶", 标题="清点卷册", 来源=task[:2], 派活人="南舟", 父任务="")
        row.update(fields)
        self.event(task, "开卡", **row)

    def run_dir(self, task, rnd):
        return self.home / "交付" / task / rnd

    def receipt(self, task, rnd, minute=2, **changes):
        run = self.run_dir(task, rnd)
        write(run / "结果.txt", "仅供内阅，已整理。\n")
        receipt = dict(任务编号=task, 轮次编号=rnd, 项目="浮叶", 工人="抄录员",
                       状态="执行完成", 退出码=0, 进程组已回收=True,
                       开始="2003-04-05T10:%02d:10Z" % minute,
                       结束="2003-04-05T10:%02d:50Z" % minute,
                       结果sha256=hashlib.sha256((run / "结果.txt").read_bytes()).hexdigest())
        receipt.update(changes)
        write(run / "回执.json", receipt)

    def safe(self, text):
        for marker in (*PRIVATE, str(self.case), str(self.work), "Traceback (most recent"):
            self.assertNotIn(marker, text)
        self.assertNotRegex(text, r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|/(?:Users|private|tmp|home)/")

    def cli(self, *args, code=0):
        before = snapshot(self.work)
        result = subprocess.run([str(self.aw), *args], cwd=self.case, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True,
                                encoding="utf-8", timeout=15)
        self.assertEqual(snapshot(self.work), before, "查询改变了数据、工作目录或命令副本")
        self.safe(result.stdout)
        self.safe(result.stderr)
        self.assertEqual(result.returncode, code, (args, result.stderr))
        if code:
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.strip())
            return result.stderr
        self.assertTrue(result.stdout.strip())
        return result.stdout

    def relative(self, path):
        self.assertTrue(path.strip())
        self.assertFalse(PurePosixPath(path).is_absolute())
        self.assertNotIn("..", path.split("/"))
        self.assertNotRegex(path, r"^(?:~|[A-Za-z][A-Za-z0-9+.-]*://|[A-Za-z]:/)|[\\\r\n\x00]")

    def schema(self, task):
        self.assertIsInstance(task, dict)
        for key in ("id", "project", "source", "owner", "title", "state", "round", "next"):
            self.assertIsInstance(task.get(key), str, key)
        self.assertIn(task["state"], STATES)
        self.assertRegex(task["next"], CHINESE)
        self.assertNotRegex(task["next"], r"[\r\n]|(?<![a-zA-Z])(?:bin/)?aw\s|\$\(")
        for key in ("evidence", "warnings"):
            self.assertIsInstance(task.get(key), list, key)
            for value in task[key]:
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip())
        for path in task["evidence"]:
            self.relative(path)
        self.assertIn("handoff", task)
        handoff = task["handoff"]
        if handoff is not None:
            self.assertIsInstance(handoff, dict)
            for key in ("owner", "progress", "next", "evidence"):
                self.assertIsInstance(handoff.get(key), str, key)
            if handoff["evidence"]:
                self.relative(handoff["evidence"])

    def tasks(self, alias="接手", *ids):
        raw = self.cli(alias, *ids, "--json")
        try:
            doc = json.loads(raw, parse_constant=reject_constant)
        except ValueError as error:
            self.fail("stdout 必须只有一个 JSON 对象，解析失败 %s" % error)
        self.safe(json.dumps(doc, ensure_ascii=False))
        self.assertIsInstance(doc, dict)
        self.assertIs(type(doc.get("version")), int)
        self.assertEqual(doc["version"], 1)
        self.assertIsInstance(doc.get("tasks"), list)
        rows = doc["tasks"]
        for task in rows:
            self.schema(task)
        keys = [task["id"] for task in rows]
        self.assertEqual(keys, list(ids) if ids else sorted(set(keys)))
        return rows

    def one(self, task=FIRST, alias="handoff"):
        return self.tasks(alias, task)[0]

    def verify_first(self, task):
        self.assertEqual(task["state"], "verify")
        self.assertTrue(task["warnings"])
        advice = task["next"]
        self.assertRegex(advice, r"核|查|确认|联系|询|沟通|协调|问|对齐")
        self.assertRegex(advice, r"原|负责|派活人|派单|南舟|归属|经手|交接|对话")
        # “不要重派”和“建议重派”含义相反。分别检查否定和肯定的建议。
        self.assertNotRegex(advice, r"(?:^|[，。；：]|立即|直接|建议|可以|请|马上)\s*"
                            r"(?:重派|再派|重新(?:派|启|发)|重复(?:派|启)|派活|启动新轮)")

    def test_help_and_errors(self):
        for alias in ALIASES:
            with self.subTest(alias=alias):
                self.cli(alias, "--help")
                self.cli(alias, "--invalid-option=/tmp/错参标识", code=2)
                self.cli(alias, FIRST, SECOND, "--json", code=2)
        self.open_card(FIRST)
        self.cli("接手", THIRD, code=1)
        self.cli("handoff", THIRD, "--json", code=1)

    def test_absent_and_empty_root(self):
        for present in (False, True):
            if present:
                self.home.mkdir()
            for alias in ALIASES:
                with self.subTest(alias=alias, present=present):
                    self.assertRegex(self.cli(alias), CHINESE)
                    self.assertEqual(self.tasks(alias), [])
                    self.assertEqual(self.home.exists(), present)

    def test_all_in_flight_sorted_in_both_views(self):
        self.open_card(THIRD, 标题="补齐索引")
        self.open_card(SECOND, 标题="清点插页")
        self.event(SECOND, "卡住", 原因="等待纸样")
        self.open_card(FIRST)
        self.open_card("FD-20030405-01")
        self.event("FD-20030405-01", "完成", 结论="通过", 摘要="核对完毕")
        self.open_card("AB-20030405-01")
        self.event("AB-20030405-01", "放弃", 原因="取消")
        wanted = [(FIRST, "pending"), (SECOND, "blocked"), (THIRD, "pending")]
        for alias in ALIASES:
            with self.subTest(alias=alias):
                rows = self.tasks(alias)
                self.assertEqual([(r["id"], r["state"]) for r in rows], wanted)
                text = self.cli(alias)
                self.assertNotIn("FD-20030405-01", text)
                self.assertNotIn("AB-20030405-01", text)
                lines = [s for s in text.splitlines() if any(k in s for k, _ in wanted)]
                self.assertEqual(len(lines), len(wanted))
                for line, (key, _) in zip(lines, wanted):
                    self.assertIn(key, line)
                    self.assertRegex(line.replace("待派", ""), r"下一|建议|先|核|验|补|等|协调|确认|联系|派|恢复|准备|查|决定|→")
                self.assertRegex(lines[1], r"卡住|阻|受限|blocked")
        self.event(SECOND, "恢复")
        self.assertEqual(self.one(SECOND)["state"], "pending")

    def test_raw_ledger_original_id_and_actual_source(self):
        # 旧卡片路径和原始开卡字段。子卡继承父号前缀，实际来源可不同。
        self.open_card(FIRST)
        child = FIRST + "-A"
        name = child + "-r1.txt"
        self.open_card(child, 来源="QZ", 父任务=FIRST, 卡片文件="runs/" + name,
                       原始={"备注": "原文星砂"})
        write(self.home / "任务卡" / name, "项目：浮叶\n私页落款\n")
        row = self.one(child)
        self.assertEqual((row["source"], row["project"], row["title"]),
                         ("QZ", "浮叶", "清点卷册"))
        self.assertIsNone(row["handoff"])
        self.assertEqual(row["round"], "")
        text = self.cli("接手", child)
        for value in (child, "QZ", "浮叶", "南舟"):
            self.assertIn(value, text)

    def test_project_match_roles_and_latest_explicit_handoff(self):
        write(self.home / "配置/项目表.json", {"项目": {
            "浮叶集": {"负责对话": "蓝亭"}, "浮叶": {"负责对话": "青廊",
            "聊天ID": "CHAT_CANARY", "threadId": CHAT_ID}}})
        self.open_card(FIRST)
        self.open_card(SECOND, 项目="浮叶集")
        write(self.home / "资料/初稿.txt", "未刊底稿\n")
        write(self.home / "资料/目录.txt", "未刊底稿\n")
        self.event(FIRST, "备注", 内容="交接｜白石｜收到初稿｜核对名称｜资料/初稿.txt")
        self.event(FIRST, "备注", 内容="交接｜石竹｜核完名称｜复核目录｜资料/目录.txt")
        self.event(FIRST, "备注", 内容="暗记花窗")
        self.event(FIRST, "备注", 内容="交接｜原文星砂｜残缺")
        row = self.one()
        self.assertIsInstance(row["handoff"], dict)
        for key, value in dict(owner="石竹", progress="核完名称", next="复核目录",
                               evidence="资料/目录.txt").items():
            self.assertEqual(row["handoff"][key], value)
        self.assertEqual(row["dispatcher"], "南舟")
        self.assertEqual(row["project_owner"], "青廊")
        self.assertEqual(row["owner"], "石竹")
        # 残缺备注本身也会告警，不能用它代替交接人与登记冲突的提示。
        conflict = r"(?=.*(?:交接|接手))(?=.*(?:登记|项目负责)).*(?:不一致|冲突|不符|不同)"
        self.assertRegex("\n".join(row["warnings"]), conflict)
        text = self.cli("接手", FIRST)
        self.assertRegex(text, conflict)
        for value in ("南舟", "青廊", "石竹", "核完名称", "复核目录", "资料/目录.txt"):
            self.assertIn(value, text)
        self.assertNotIn("蓝亭", text)
        self.assertNotIn("蓝亭", json.dumps(row, ensure_ascii=False))
        other = self.cli("handoff", SECOND)
        self.assertIn("蓝亭", other)
        self.assertNotIn("青廊", other)
        second = self.one(SECOND)
        self.assertIsNone(second["handoff"])
        self.assertEqual(second["dispatcher"], "南舟")
        self.assertEqual(second["project_owner"], "蓝亭")
        self.assertEqual(second["owner"], "蓝亭")

    def test_same_title_and_dispatcher_do_not_merge_projects(self):
        # 任务标题和派活人同名。两个项目登记的负责对话不能互相替代。
        write(self.home / "配置/项目表.json", {"项目": {
            "青禾": {"负责对话": "南舟"}, "青禾志": {"负责对话": "北窗"}}})
        self.open_card(FIRST, 项目="青禾")
        self.open_card(SECOND, 项目="青禾志")
        self.event(FIRST, "卡住", 原因="缺第二卷")
        rows = self.tasks()
        self.assertEqual([(r["id"], r["project"], r["state"]) for r in rows],
                         [(FIRST, "青禾", "blocked"), (SECOND, "青禾志", "pending")])
        self.assertEqual(rows[0]["owner"], "南舟")
        self.assertNotIn("北窗", self.cli("接手", FIRST))
        self.assertIn("北窗", self.cli("接手", SECOND))

    def test_unregistered_project_and_unknown_source(self):
        write(self.home / "配置/项目表.json", {"项目": {"旧集": {"负责对话": "石桥"}}})
        self.open_card(FIRST, 项目="旧集续编", 来源="", 派活人="")
        row = self.one()
        self.assertEqual((row["project"], row["source"], row["owner"]), ("旧集续编", "", ""))
        self.assertIsNone(row["handoff"])
        self.assertNotIn("石桥", json.dumps(row, ensure_ascii=False))
        self.assertNotIn("石桥", self.cli("接手", FIRST))

    def test_empty_slot_never_supplies_a_round(self):
        self.open_card(FIRST)
        self.run_dir(FIRST, "r1").mkdir(parents=True)
        write(self.home / "任务卡" / (FIRST + "-r2.txt"), "项目：浮叶\n")
        row = self.one()
        self.assertIn(row["state"], {"pending", "verify"})
        self.assertEqual(row["round"], "")
        if row["state"] == "verify":
            self.verify_first(row)

    def test_unconfirmed_run_no_redispatch(self):
        self.open_card(FIRST)
        self.event(FIRST, "备注", 内容="立即重派。暗记花窗")
        write(self.run_dir(FIRST, "r3") / "运行信息.json",
              {"开始": "2003-04-05T10:05:00Z", "工人": "抄录员", "超时秒": 60,
               "模型": "仅供内阅", "命令行": "COMMAND_CANARY"})
        row = self.one()
        self.verify_first(row)
        self.assertEqual(row["round"], "r3")
        self.assertIn("交付/%s/r3/运行信息.json" % FIRST, row["evidence"])
        text = self.cli("接手", FIRST)
        self.assertRegex(text, r"核实|核查|查证|确认|核对|待查|verify")
        # 普通备注不能变成接手指令。
        self.assertNotRegex(text, r"(立即|建议|直接|可以|请)(重派|再派|重新派|派活)")

    def test_completed_receipt_still_needs_review(self):
        self.open_card(FIRST)
        self.receipt(FIRST, "r9")
        self.receipt(FIRST, "r10", 3)
        row = self.one()
        self.assertEqual((row["state"], row["round"]), ("review", "r10"))
        self.assertIn("交付/%s/r10/回执.json" % FIRST, row["evidence"])
        self.assertRegex(row["next"], r"验|核|查|审|检|比对")
        text = self.cli("接手", FIRST)
        self.assertIn("r10", text)
        self.assertRegex(text, r"待验|验收|审|复核|核验|review")
        self.assertNotRegex(text, "已验收通过|验收已通过|已经结案")

    def test_conflicting_receipt_identity(self):
        self.open_card(FIRST)
        for mismatch in (dict(任务编号=SECOND), dict(轮次编号="r2")):
            with self.subTest(mismatch=mismatch):
                self.receipt(FIRST, "r1", **mismatch)
                self.verify_first(self.one())

    def test_terminal_cards_by_id_only(self):
        for key, decision in ((FIRST, "通过"), (SECOND, "未通过"), (THIRD, "放弃")):
            self.open_card(key)
            if decision == "放弃":
                self.event(key, "放弃", 原因="资料撤回")
            else:
                self.receipt(key, "r1", self.seq)
                self.event(key, "完成", 结论=decision, 摘要="私页落款")
            row = self.one(key)
            self.assertEqual(row["state"], "abandoned" if decision == "放弃" else "done")
            text = self.cli("接手", key)
            for value in (key, "浮叶", "南舟", decision):
                self.assertIn(value, text)
            if decision == "通过":
                self.assertNotIn("未通过", text)
            if decision != "放弃":
                self.assertEqual(row["round"], "r1")
                self.assertIn("交付/%s/r1/回执.json" % key, row["evidence"])
                self.assertRegex(text, r"2003|04[-月/]05|\d{1,2}:\d{2}")
                self.assertRegex(text, r"回执\.json|结果\.txt|账本\.jsonl")
        self.assertEqual(self.tasks(), [])

    def test_reopen_drops_previous_cycle(self):
        for key in (FIRST, SECOND):
            with self.subTest(task=key):
                self.open_card(key)
                self.receipt(key, "r1", self.seq)
                self.event(key, "备注", 内容="交接｜白石｜整理完毕｜复核｜交付/%s/r1/结果.txt" % key)
                if key == FIRST:
                    self.event(key, "完成", 结论="通过", 摘要="旧版归档")
                else:
                    self.event(key, "放弃", 原因="曾撤回")
                self.event(key, "恢复", 轮次="r2", 原因="再次整理")
                self.run_dir(key, "r2").mkdir()
                row = self.one(key)
                self.assertEqual((row["state"], row["round"], row["handoff"]),
                                 ("reopened", "", None))
                self.receipt(key, "r2", self.seq)
                current = self.one(key)
                self.assertEqual((current["state"], current["round"], current["handoff"]),
                                 ("review", "r2", None))
                self.event(key, "备注", 内容="交接｜东篱｜新稿到齐｜核对新版｜交付/%s/r2/结果.txt" % key)
                handoff = self.one(key)["handoff"]
                self.assertIsInstance(handoff, dict)
                self.assertEqual(handoff["owner"], "东篱")

    def test_restricted_text_never_reprinted(self):
        self.open_card(FIRST, 项目="聊天ID=" + CHAT_ID, 标题="提示词 PROMPT_CANARY\n" + "花" * 600 + "长文尾签",
                       派活人="口令=示例口令", 卡片文件=str(self.home / "PATH_CANARY/卡.txt"))
        self.event(FIRST, "备注", 内容="原文星砂")
        self.event(FIRST, "备注", 内容="交接｜聊天ID=CHAT_CANARY｜口令=示例口令｜"
                   "bin/aw COMMAND_CANARY｜../PATH_CANARY/私页落款")
        self.event(FIRST, "卡住", 原因="聊天记录 私页落款\n提示词 PROMPT_CANARY")
        write(self.home / "任务卡" / (FIRST + "-r1.txt"), "未刊底稿\n")
        self.receipt(FIRST, "r1", 2, 项目="聊天ID=" + CHAT_ID, threadId=CHAT_ID, 提示词="暗记花窗")
        for ids in ((), (FIRST,)):
            with self.subTest(ids=ids):
                rows = self.tasks("handoff", *ids)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["state"], "blocked")
                self.assertNotIn("花" * 500, json.dumps(row, ensure_ascii=False))
                text = self.cli("接手", *ids)
                self.assertIn(FIRST, text)
                self.assertNotIn("花" * 500, text)

    def test_bad_ledger_line_and_no_partial_output(self):
        self.open_card(FIRST)
        self.event(FIRST, "备注", 内容="原文星砂")
        valid = self.book.read_bytes()
        duplicate = valid.splitlines(keepends=True)[0]
        bad = {"断行": '{"内容":"坏行原字"\n'.encode(), "重复开卡": duplicate,
               "末行缺换行": valid.splitlines()[1]}
        for label, tail in bad.items():
            self.book.write_bytes(valid + tail)
            for args in (("接手",), ("handoff", FIRST, "--json")):
                with self.subTest(args=args, damage=label):
                    error = self.cli(*args, code=1)
                    self.assertRegex(error, r"(?<!\d)3(?!\d)")

    def test_read_failure_is_not_empty_success(self):
        self.book.mkdir(parents=True)
        self.cli("接手", code=1)
        self.cli("handoff", "--json", code=1)


if __name__ == "__main__":
    unittest.main()
