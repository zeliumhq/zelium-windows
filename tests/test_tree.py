# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/tree.py: the links 7z cannot pack, the mtime marker, and unpacking with
several 7z x at once.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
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


def entry(name, size=0, extra=b''):
    info = zipfile.ZipInfo(name)
    info.file_size = size
    info.extra = extra
    return info


def chromium_like():
    """The zip entries of a tree shaped like Chromium's: one heavy directory of many, a few
    light ones, and files at every level"""
    infos = [entry('src/'), entry('src/BUILD.gn', 4096), entry('README', 100)]
    for top in ('third_party', 'chrome', 'out', 'v8', 'base'):
        infos.append(entry(f'src/{top}/'))
        count = 40 if top == 'third_party' else 6
        for index in range(count):
            infos.append(entry(f'src/{top}/m{index}/'))
            for file in range(index % 7 + 3):
                infos.append(entry(f'src/{top}/m{index}/f{file}.cc', 1000 * (index + file + 1)))
    infos.append(entry('src/out/Default/'))
    infos.append(entry('src/out/Default/helium.dll.lib', 50_000_000))
    return infos


def weight(info):
    return (0 if info.is_dir() else info.file_size) + tree.ENTRY_WEIGHT


def ntfs_extra(mtime_ns, atime_ns):

    def filetime(ns):
        return ns // 100 + tree._FILETIME_EPOCH  # pylint: disable=protected-access

    times = struct.pack('<QQQ', filetime(mtime_ns), filetime(atime_ns), filetime(mtime_ns))
    body = b'\0\0\0\0' + struct.pack('<HH', 1, 24) + times
    # Another field before it, as zips have.
    return struct.pack('<HH', 0x5455, 5) + b'\1\0\0\0\0' + struct.pack('<HH', 0x000a,
                                                                          len(body)) + body


class UnpackPlanTest(unittest.TestCase):

    def owners(self, infos, lists):
        """{entry name: list index} by the way 7z matches a list's names"""
        found = {}
        for info in infos:
            parts = tuple(info.filename.rstrip('/').casefold().split('/'))
            for index, paths in enumerate(lists):
                for path in paths:
                    if parts[:len(path)] == tuple(name.casefold() for name in path):
                        found.setdefault(info.filename, []).append(index)
        return found

    def test_every_entry_in_one_list(self):
        infos = chromium_like()
        lists, split = tree.unpack_plan(infos, jobs=4)
        self.assertEqual(len(lists), 4)
        owners = self.owners(infos, lists)
        split_names = {'/'.join(path) + '/' for path, _ in split}
        for info in infos:
            with self.subTest(entry=info.filename):
                if info.filename in split_names:
                    self.assertNotIn(info.filename, owners)
                else:
                    self.assertEqual(len(owners.get(info.filename, [])), 1)
        self.assertIn(('src',), [path for path, _ in split])
        self.assertIn(('src', 'third_party'), [path for path, _ in split])

    def test_lists_about_as_heavy(self):
        infos = [info for info in chromium_like() if not info.filename.startswith('src/out/D')]
        lists, _ = tree.unpack_plan(infos, jobs=4)
        loads = [0] * len(lists)
        for info in infos:
            for index in self.owners(infos, lists).get(info.filename, []):
                loads[index] += weight(info)
        total = sum(weight(info) for info in infos)
        self.assertLess(max(loads), total / 4 * 1.2, loads)

    def test_a_heavy_file_alone(self):
        lists, _ = tree.unpack_plan(chromium_like(), jobs=4)
        heavy, = [paths for paths in lists if ('src', 'out', 'Default', 'helium.dll.lib') in paths]
        self.assertEqual(heavy, [('src', 'out', 'Default', 'helium.dll.lib')])

    def test_at_most_max_parts(self):
        lists, _ = tree.unpack_plan(chromium_like(), jobs=4, max_parts=12)
        self.assertLessEqual(sum(len(paths) for paths in lists), 12)

    def test_keeps_directories_of_odd_names_whole(self):
        for odd in ('-rf', ' lead', 'trail.', 'trail ', 'star*', 'what?', 'k\u00e4se', 'quote"',
                    'semi;colon'):
            with self.subTest(name=odd):
                infos = [entry('a/'), entry('b/', 0), entry('b/one', 10**6)]
                infos += [entry(f'a/{index}', 10**6) for index in range(30)]
                infos.append(entry(f'a/{odd}', 10))
                lists, split = tree.unpack_plan(infos, jobs=4)
                self.assertNotIn(('a',), [path for path, _ in split])
                self.assertIn(('a',), [path for paths in lists for path in paths])

    def test_keeps_directories_of_names_alike_but_for_case_whole(self):
        infos = [entry('a/'), entry('b/one', 10**6), entry('a/Name', 10**6),
                 entry('a/name', 10**6)] + [entry(f'a/{index}', 10**6) for index in range(30)]
        _, split = tree.unpack_plan(infos, jobs=4)
        self.assertNotIn(('a',), [path for path, _ in split])

    def test_refuses_what_it_cannot_take_apart(self):
        cases = {
            'odd top': [entry('-top/x', 1), entry('b', 1)],
            'empty': [],
            'up': [entry('a/../b', 1)],
            'backslash': [entry('a\\b', 1)],
            'twice': [entry('a/b', 1), entry('a/b', 1)],
            'file and directory': [entry('a', 1), entry('a/b', 1)],
            'double slash': [entry('a//b', 1)],
        }
        for case, infos in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(tree.PlanError):
                    tree.unpack_plan(infos, jobs=4)

    def test_check_finds_a_gap_and_an_overlap(self):
        infos = [entry('a/x', 1), entry('a/y', 1), entry('b', 1)]
        tree.check_plan(infos, [[('a', 'x'), ('b',)], [('a', 'y')]], [('a',)])
        with self.assertRaisesRegex(tree.PlanError, 'a/y is in no list'):
            tree.check_plan(infos, [[('a', 'x'), ('b',)]], [('a',)])
        with self.assertRaisesRegex(tree.PlanError, 'in more than one part'):
            tree.check_plan(infos, [[('a',), ('b',)], [('a', 'y')]], [])
        with self.assertRaisesRegex(tree.PlanError, 'in two lists'):
            tree.check_plan(infos, [[('A',), ('b',)], [('a',)]], [])

    def test_ntfs_times(self):
        mtime_ns, atime_ns = 1_797_404_400_987_654_300, 1_797_404_500_123_456_700
        self.assertEqual(tree.ntfs_times(entry('a/', extra=ntfs_extra(mtime_ns, atime_ns))),
                         (atime_ns, mtime_ns))
        self.assertIsNone(tree.ntfs_times(entry('a/')))
        self.assertIsNone(tree.ntfs_times(entry('a/', extra=b'\x0a\x00\x30\x00\0\0')))

    def test_restores_the_times_of_split_directories(self):
        mtime_ns, atime_ns = 1_797_404_400_987_654_300, 1_797_404_500_123_456_700
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / 'a' / 'b').mkdir(parents=True)
            split = [(('a',), entry('a/')), (('a', 'b'), entry('a/b/', extra=ntfs_extra(
                mtime_ns, atime_ns))), (('a', 'c'), None)]
            self.assertEqual(tree.restore_times(split, temp), 1)
            self.assertEqual((Path(temp) / 'a' / 'b').stat().st_mtime_ns, mtime_ns)


class FakeProcess:

    def __init__(self, code):
        self.code = code

    def wait(self):
        return self.code


class UnpackTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.archive = self.temp / 'tree.zip'
        with zipfile.ZipFile(self.archive, 'w') as archive:
            for info in chromium_like():
                if info.is_dir():
                    archive.writestr(info.filename, b'')
                else:
                    archive.writestr(info.filename, b'x')
        self.commands, self.lists, self.single = [], [], []

    def runner(self, codes):
        codes = iter(codes)

        def run(command):
            self.commands.append(command)
            listfile = command[-1][1:]
            with open(listfile, 'rb') as stream:
                self.lists.append(stream.read())
            return FakeProcess(next(codes))

        return run

    def run_single(self, command, check):
        self.assertFalse(check)
        self.single.append(command)
        return subprocess.CompletedProcess(command, 0)

    def unpack(self, jobs=4, codes=(0, 0, 0, 0)):
        with contextlib.chdir(self.temp), contextlib.redirect_stdout(io.StringIO()) as output:
            tree.unpack(str(self.archive), jobs, '7zz', runner=self.runner(codes),
                        run=self.run_single)
        return output.getvalue()

    def test_lists_at_once(self):
        output = self.unpack()
        self.assertEqual(len(self.commands), 4)
        self.assertEqual(self.single, [])
        for command in self.commands:
            self.assertEqual(command[:7], ['7zz', 'x', str(self.archive), '-y', '-bso0', '-bsp0',
                                           '-scsUTF-8'])
            self.assertTrue(command[7].startswith('@'))
        for listed in self.lists:
            self.assertTrue(listed.endswith(b'\r\n'))
            self.assertNotIn(b'\n', listed.replace(b'\r\n', b''))
        names = b''.join(self.lists).decode().split('\r\n')
        self.assertIn(os.path.join('src', 'third_party', 'm0'), names)
        self.assertIn('README', names)
        self.assertIn('with 4 7z x at once', output)

    def test_one_7z_when_one_of_the_lists_fails(self):
        output = self.unpack(codes=(0, 2, 0, 0))
        self.assertEqual(self.single, [['7zz', 'x', str(self.archive), '-y', '-bso0', '-bsp0']])
        self.assertIn('::warning::A 7z x of the plan failed', output)

    def test_one_7z_for_one_job(self):
        self.unpack(jobs=1)
        self.assertEqual(self.commands, [])
        self.assertEqual(len(self.single), 1)

    def test_one_7z_without_a_plan(self):
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('-odd/file', b'x')
        output = self.unpack()
        self.assertEqual(self.commands, [])
        self.assertEqual(len(self.single), 1)
        self.assertIn('no plan', output)


SEVEN_ZIP = shutil.which('7z') or shutil.which('7zz')


@unittest.skipUnless(SEVEN_ZIP, 'no 7-Zip')
class SevenZipTest(unittest.TestCase):
    """What 4 7z x unpack is what one does, file and directory times included"""

    def test_same_as_one_7z(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            source = temp / 'source'
            base_ns = 1_797_404_400_123_456_700
            for index, info in enumerate(chromium_like()):
                path = source / info.filename
                if info.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(os.urandom(min(info.file_size, 4096)))
            paths = sorted(source.rglob('*'), key=lambda p: -len(p.parts))
            for index, path in enumerate(paths):
                os.utime(path, ns=(base_ns + index * 1_000_100, base_ns + index * 1_000_100))
            archive = temp / 'tree.zip'
            subprocess.run([SEVEN_ZIP, 'a', '-tzip', '-mx=1', '-mtc=on', '-bso0', '-bsp0',
                            str(archive), '.'], cwd=source, check=True)
            found = {}
            for jobs in (1, 4):
                target = temp / f'jobs-{jobs}'
                target.mkdir()
                with contextlib.chdir(target), contextlib.redirect_stdout(io.StringIO()) as output:
                    tree.unpack(str(archive), jobs, SEVEN_ZIP)
                if jobs > 1:
                    self.assertIn(f'with {jobs} 7z x at once', output.getvalue())
                    self.assertNotIn('::warning::', output.getvalue())
                found[jobs] = {
                    path.relative_to(target).as_posix(): (path.is_dir(), path.stat().st_size if
                                                          path.is_file() else 0,
                                                          path.stat().st_mtime_ns)
                    for path in target.rglob('*')
                }
            self.assertEqual(found[4], found[1])
            self.assertEqual(len(found[1]), len(chromium_like()))


if __name__ == '__main__':
    unittest.main()
