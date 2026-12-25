"""Read policy and explicit host-execution contracts; no kernel sandbox claim."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import repro


def expressions(profile):
    """Independent reader for the literal/subpath/boolean SBPL subset in this profile."""
    tokens = iter(re.findall(r'"(?:\\.|[^"\\])*"|[()]|[^\s()]+', profile))
    def read(token):
        if token != '(':
            return json.loads(token) if token.startswith('"') else token
        result = []
        for token in tokens:
            if token == ')':
                return result
            result.append(read(token))
        raise AssertionError('unterminated profile expression')
    return [read(token) for token in tokens]


def denied(profile, operation, path):
    # This verifies emitted policy coverage, not Seatbelt's actual enforcement.
    def matches(expr):
        kind, *args = expr
        if kind == 'subpath':
            return path == args[0] or path.startswith(args[0].rstrip('/') + '/')
        if kind == 'literal':
            return path == args[0]
        if kind == 'require-not':
            return not matches(args[0])
        if kind == 'require-all':
            return all(matches(arg) for arg in args)
        raise AssertionError('unhandled policy filter: ' + kind)
    for rule in expressions(profile):
        if rule[0] != 'deny':
            continue
        operations = [item for item in rule[1:] if isinstance(item, str)]
        filters = [item for item in rule[1:] if isinstance(item, list)]
        if any(operation == op or op.endswith('*') and operation.startswith(op[:-1])
               for op in operations):
            if not filters or any(matches(item) for item in filters):
                return True
    return False


class SecurityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.work = self.base / 'copy "quoted" \\ path'
        self.work.mkdir()
        self.home = self.base / 'fake-home'
        self.home.mkdir()

    def profile(self):
        with mock.patch.object(Path, 'home', return_value=self.home):
            return repro.sandbox_profile(self.work)

    def test_system_startup_paths_remain_readable(self):
        profile = self.profile()
        allowed = [self.work / 'test.py', self.work / '.home/config',
                   Path('/usr/bin/python3'), Path('/bin/sh'), Path('/sbin/mount'),
                   Path('/System/Library/dyld/dyld_shared_cache_arm64e'),
                   Path('/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld/cache'),
                   Path('/Library/Developer/SDKs/a'), Path('/Library/Frameworks/Python.framework/a'),
                   Path('/Applications/Xcode.app/Contents/Developer/a'),
                   Path('/private/etc/localtime'), Path('/dev/urandom'),
                   Path('/Library/Preferences/system.plist')]
        for operation in ('file-read-data', 'file-read-xattr', 'file-read-metadata'):
            for path in allowed:
                with self.subTest(operation=operation, allowed=path):
                    self.assertFalse(denied(profile, operation, str(path)))

    def test_home_other_temporary_and_volume_paths_are_denied(self):
        profile = self.profile()
        forbidden = [self.home / name for name in (
            '.ssh/id_test', '.codex/auth.json', '.claude/login', '.hermes/.env',
            '.config/login', '.aws/credentials', '.gnupg/key', '.netrc',
            'Library/Keychains/fake', 'AgentWork/other-round/file', 'Documents/file')]
        forbidden += [self.base / 'sibling/file', Path(str(self.work) + '-sibling/file')]
        for root in ('/Users/another-user', '/home/another-user', '/private/var/root',
                     '/private/tmp', '/private/var/tmp', '/private/var/folders',
                     '/Volumes', '/Library/Keychains'):
            forbidden += [Path(root) / 'synthetic-file',
                          Path('/System/Volumes/Data' + root) / 'synthetic-file']
        forbidden += [Path('/tmp/other/file'), Path('/var/tmp/other/file'),
                      Path('/var/folders/other/file'), Path('/var/root/file')]
        for operation in ('file-read-data', 'file-read-xattr', 'file-read-metadata'):
            for path in forbidden:
                with self.subTest(operation=operation, forbidden=path):
                    self.assertTrue(denied(profile, operation, str(path)))

    def test_only_copy_ancestors_have_open_and_metadata_exception(self):
        profile = self.profile()
        self.assertFalse(denied(profile, 'file-read-metadata', str(self.base)))
        self.assertFalse(denied(profile, 'file-read-data', str(self.base)))
        self.assertTrue(denied(profile, 'file-read-xattr', str(self.base)))
        self.assertTrue(denied(profile, 'file-read-metadata', str(self.home)))
        # System parents remain readable: no global read allowlist in r2.
        for path in ('/', '/Applications', '/System', '/private/etc', '/dev'):
            self.assertFalse(denied(profile, 'file-read-data', path))

    def test_custom_home_and_data_root_outside_standard_roots(self):
        # Literal paths only; do not create or read anything at these locations.
        with mock.patch.object(Path, 'home', return_value=Path('/custom/users/alice')):
            profile = repro.sandbox_profile(self.work, Path('/custom/frclyo-data'))
        for path in ('/custom/users/alice/.ssh/test', '/custom/frclyo-data/other-round/file',
                     '/System/Volumes/Data/custom/users/alice/.ssh/test',
                     '/System/Volumes/Data/custom/frclyo-data/other-round/file'):
            self.assertTrue(denied(profile, 'file-read-data', path), path)
        self.assertFalse(denied(profile, 'file-read-data', '/custom/ordinary-system-file'))

    def test_copy_alias_and_temporary_parent_are_not_blanket_grants(self):
        with mock.patch.object(Path, 'home', return_value=self.home):
            profile = repro.sandbox_profile(Path('/private/tmp/repro-copy'))
        for path in ('/private/tmp/repro-copy/result', '/tmp/repro-copy/result',
                     '/System/Volumes/Data/private/tmp/repro-copy/result'):
            self.assertFalse(denied(profile, 'file-read-data', path), path)
        for path in ('/private/tmp/repro-copy-evil/result', '/tmp/other/result',
                     '/System/Volumes/Data/private/tmp/other/result'):
            self.assertTrue(denied(profile, 'file-read-data', path), path)

    def test_write_and_network_restrictions_are_preserved(self):
        profile = self.profile()
        for path in (self.work / 'output', Path('/dev/null')):
            self.assertFalse(denied(profile, 'file-write-data', str(path)))
        for path in (self.home / 'file', self.base / 'other', Path('/usr/local/file')):
            self.assertTrue(denied(profile, 'file-write-data', str(path)))
        self.assertTrue(denied(profile, 'network-outbound', ''))

    def test_environment_drops_injection_and_keeps_all_caches_in_copy(self):
        hostile = {'PATH': '/fake/host/bin', 'HOME': '/fake/host/home',
                   'DEVELOPER_DIR': '/fake/developer', 'SDKROOT': '/fake/sdk',
                   'PYTHONPATH': '/fake/python', 'DYLD_INSERT_LIBRARIES': '/fake/lib',
                   'NODE_OPTIONS': '--require /fake/code', 'FAKE_API_KEY': 'synthetic',
                   'CLANG_MODULE_CACHE_PATH': '/fake/clang', 'npm_config_cache': '/fake/npm'}
        with mock.patch.dict(os.environ, hostile):
            env = repro.environment(self.work)
        self.assertEqual(env['PATH'], '/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin')
        for name in ('SDKROOT', 'PYTHONPATH', 'DYLD_INSERT_LIBRARIES', 'NODE_OPTIONS', 'FAKE_API_KEY'):
            self.assertNotIn(name, env)
        for name in ('HOME', 'CFFIXED_USER_HOME', 'TMPDIR', 'TMP', 'TEMP',
                     'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME',
                     'CLANG_MODULE_CACHE_PATH', 'SWIFT_MODULECACHE_PATH',
                     'SWIFTPM_MODULECACHE_OVERRIDE', 'LLVM_CACHE_DIR',
                     'npm_config_cache', 'NODE_COMPILE_CACHE'):
            self.assertTrue(Path(env[name]).is_relative_to(self.work), name)
            self.assertTrue(Path(env[name]).is_dir(), name)
        self.assertEqual(env['PYTHONNOUSERSITE'], '1')
        self.assertIn(env['DEVELOPER_DIR'], ('/Applications/Xcode.app/Contents/Developer',
                                          '/Library/Developer/CommandLineTools'))

    def test_unapproved_interpreter_cannot_add_read_grants(self):
        with mock.patch.object(repro.sys, 'executable', str(self.home / 'python')):
            with self.assertRaisesRegex(repro.ReproError, '固定工具链读集合'):
                repro.check_execution_mode(False, False)
        profile = self.profile()
        self.assertTrue(denied(profile, 'file-read-data', str(self.home / 'python')))

    def test_no_confirmation_rejected_before_config_copy_or_launch(self):
        for flag in ('--不套沙箱', '--no-sandbox'):
            with mock.patch.object(repro.config, 'root_dir') as root, \
                    mock.patch.object(repro, 'reproduce') as execute, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(repro.main(['TEST-safety', 'r1', flag]), 1)
                self.assertIn('默认沙箱', err.getvalue())
                self.assertIn('--我已审阅测试代码', err.getvalue())
                root.assert_not_called()
                execute.assert_not_called()

    def test_confirmation_alone_and_abbreviations_do_not_authorize(self):
        for args in (['--我已审阅测试代码'], ['--no-sandbox', '--i-have-reviewed'],
                     ['--不套沙箱', '--我已审阅']):
            with mock.patch.object(repro.config, 'root_dir') as root, \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    code = repro.main(['TEST-safety', 'r1', *args])
                except SystemExit as exc:
                    code = exc.code
                self.assertIn(code, (1, 2))
                root.assert_not_called()

    def test_direct_api_requires_confirmation_before_filesystem_access(self):
        with mock.patch.object(repro, 'ordinary_path') as path:
            with self.assertRaisesRegex(repro.ReproError, '拒绝无沙箱执行'):
                repro.reproduce(self.base, 'TEST-safety', 'r1', no_sandbox=True)
            path.assert_not_called()

    def test_both_confirmation_aliases_reach_reproduce(self):
        for flag in ('--我已审阅测试代码', '--i-have-reviewed-test-code'):
            with mock.patch.object(repro.config, 'root_dir', return_value=self.base), \
                    mock.patch.object(repro, 'reproduce', return_value=0) as execute:
                self.assertEqual(repro.main(['TEST-safety', 'r1', '--no-sandbox', flag]), 0)
                self.assertEqual(execute.call_args.args[-2:], (True, True))

    def test_warning_is_flushed_before_copy_or_execution(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            def check_order(*args):
                self.assertIn('!!! 警告', err.getvalue())
                self.assertIn('测试代码将以你的权限运行、可读你的文件、可联网', err.getvalue())
                raise repro.ReproError('synthetic stop before copying')
            with mock.patch.object(repro, 'ordinary_path', side_effect=check_order):
                with self.assertRaisesRegex(repro.ReproError, 'synthetic stop'):
                    repro.reproduce(self.base, 'TEST-safety', 'r1', no_sandbox=True,
                                    reviewed_tests=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
