# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/tree.py: the links 7z cannot pack, and the mtime marker.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import tree  # noqa: E402

# 2026-12-16 07:00:00.987654321 UTC
NOW_NS = 1_797_404_400_987_654_321


class MarkerTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.marker = self.root / tree.MARKER

    def set_mtime(self, mtime_ns):
        os.utime(self.marker, ns=(mtime_ns, mtime_ns))

    def test_holds_its_own_mtime(self):
        mtime_ns = tree.write_marker(self.root, NOW_NS)
        self.assertEqual(self.marker.read_text(encoding='ascii'), f'{mtime_ns}\n')
        self.assertEqual(self.marker.stat().st_mtime_ns, mtime_ns)
        self.assertIsNone(tree.check_marker(self.root))

    def test_mtime_has_100_ns_digits(self):
        """Its own second, with a fraction that only NTFS' 100 ns keep"""
        mtime_ns = tree.write_marker(self.root, NOW_NS)
        self.assertEqual(mtime_ns // 10**9, NOW_NS // 10**9)
        self.assertEqual(mtime_ns % 100, 0)
        for unit in (10**3, 10**6, 10**9, 2 * 10**9):
            with self.subTest(rounded_to_ns=unit):
                self.assertNotEqual(mtime_ns // unit * unit, mtime_ns)

    def test_finds_rounded_mtimes(self):
        mtime_ns = tree.write_marker(self.root, NOW_NS)
        for unit in (10**3, 10**6, 10**9):
            with self.subTest(rounded_to_ns=unit):
                self.set_mtime(mtime_ns // unit * unit)
                problem = tree.check_marker(self.root)
                self.assertIsNotNone(problem)
                self.assertIn(str(mtime_ns), problem)

    def test_finds_a_touched_marker(self):
        mtime_ns = tree.write_marker(self.root, NOW_NS)
        self.set_mtime(mtime_ns + 100)
        self.assertIn('+0.0000001 s', tree.check_marker(self.root))

    def test_finds_no_marker(self):
        self.assertIn('cannot read the mtime marker', tree.check_marker(self.root))

    def test_finds_a_broken_marker(self):
        self.marker.write_text('not a time\n', encoding='ascii')
        self.assertIn('cannot read the mtime marker', tree.check_marker(self.root))

    def test_command_line(self):

        def run(*args):
            return subprocess.run([sys.executable, '-m', 'zelium_windows.tree', *args],
                                  cwd=ROOT_DIR,
                                  capture_output=True,
                                  text=True,
                                  check=False)

        result = run('check', str(self.root))
        self.assertEqual(result.returncode, 1)
        self.assertIn('::error::The tree lost its file times on the way', result.stdout)
        result = run('mark', str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run('check', str(self.root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('File times kept to 100 ns', result.stdout)
        self.assertNotEqual(run(str(self.root)).returncode, 0)


@unittest.skipIf(os.name == 'nt', 'POSIX links')
class LinksTest(unittest.TestCase):

    def test_removes_only_links_7z_cannot_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'dir').mkdir()
            (root / 'dir' / 'file').write_text('x', encoding='ascii')
            (root / 'dir' / 'to-file').symlink_to('file')
            (root / 'dir' / 'nowhere').symlink_to('missing')
            (root / 'to-dir').symlink_to('dir')
            self.assertEqual([path for path, _ in tree.unreadable_links(str(root))],
                             [str(root / 'dir' / 'nowhere')])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                tree.remove_unreadable_links(str(root))
            self.assertIn('Links that 7z cannot read through: 1', output.getvalue())
            self.assertFalse(os.path.lexists(root / 'dir' / 'nowhere'))
            self.assertTrue((root / 'dir' / 'to-file').is_symlink())
            self.assertTrue((root / 'to-dir').is_symlink())


if __name__ == '__main__':
    unittest.main()
