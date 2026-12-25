"""Ancestor-open regression: policy simulation only, no nested kernel sandbox."""
import errno
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frclyo import execution, repro
from test_repro_security import denied


class TraversalTests(unittest.TestCase):
    def profile(self, work):
        # Synthetic absolute paths only: no access to host homes/temp trees.
        with mock.patch.object(Path, 'resolve', lambda path: path), \
                mock.patch.object(Path, 'home', return_value=Path('/Users/synthetic')):
            return repro.sandbox_profile(work, Path('/custom/data'))

    def test_execution_directory_opens_each_ancestor_under_emitted_policy(self):
        work = Path('/private/var/folders/zz/synthetic/T/frclyo-repro-copy')
        target = work / 'nested/control'
        profile = self.profile(work)
        handles, opened = {}, []

        def open_directory(path, flags, *, dir_fd=None):
            self.assertEqual(flags, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            absolute = Path(path) if dir_fd is None else handles[dir_fd] / path
            if denied(profile, 'file-read-data', str(absolute)):
                raise PermissionError(errno.EPERM, 'Operation not permitted', str(path))
            fd = len(opened) + 100
            handles[fd] = absolute
            opened.append(absolute)
            return fd

        with mock.patch.object(execution.os, 'open', side_effect=open_directory), \
                mock.patch.object(execution.os, 'close', side_effect=lambda fd: handles.pop(fd)):
            with execution.directory(target) as fd:
                self.assertEqual(handles[fd], target)
        self.assertEqual(opened, list(reversed(target.parents)) + [target])
        self.assertEqual(handles, {})

    def test_all_aliases_allow_only_literal_ancestors(self):
        for work in (Path('/private/tmp/repro "quoted" \\ copy'),
                     Path('/private/var/tmp/repro-copy'),
                     Path('/private/var/folders/zz/synthetic/T/repro-copy'),
                     Path('/custom/temp/repro-copy')):
            profile = self.profile(work)
            for alias in repro.data_path_aliases(work):
                for ancestor in alias.parents:
                    for op in ('file-read-data', 'file-read-metadata'):
                        with self.subTest(work=work, ancestor=ancestor, op=op):
                            self.assertFalse(denied(profile, op, str(ancestor)))
                # The temporary parent is always denied except its literal node.
                parent = alias.parent
                for op in ('file-read-data', 'file-read-metadata', 'file-read-xattr'):
                    for path in (parent / 'other', parent / 'other/file',
                                 Path(str(alias) + '-sibling'), Path(str(alias) + '-sibling/file')):
                        with self.subTest(work=work, path=path, op=op):
                            self.assertTrue(denied(profile, op, str(path)))
                self.assertTrue(denied(profile, 'file-read-xattr', str(parent)))
                for path in (alias, alias / 'nested', alias / 'nested/result.json'):
                    self.assertFalse(denied(profile, 'file-read-data', str(path)))
                # Opening/listing the parent must not authorize writes there.
                self.assertTrue(denied(profile, 'file-write-data', str(parent)))
                self.assertTrue(denied(profile, 'file-write-create', str(parent / 'new')))

    def test_home_data_other_temp_protection_survives_ancestor_exception(self):
        work = Path('/private/var/folders/zz/synthetic/T/repro-copy')
        profile = self.profile(work)
        for root in ('/Users/synthetic', '/custom/data', '/private/tmp/other',
                     '/private/var/tmp/other', '/private/var/folders/other',
                     '/private/var/folders/zz/synthetic/other', '/home/other',
                     '/Volumes/other', '/Library/Keychains'):
            for alias in repro.data_path_aliases(Path(root)):
                for path in (alias, alias / 'child', alias / 'child/file'):
                    for op in ('file-read-data', 'file-read-metadata', 'file-read-xattr'):
                        with self.subTest(path=path, op=op):
                            self.assertTrue(denied(profile, op, str(path)))
        self.assertTrue(denied(profile, 'network-outbound', ''))


if __name__ == '__main__':
    unittest.main(verbosity=2)
