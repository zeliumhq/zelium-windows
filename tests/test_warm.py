# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/warm.py, the remote cache's warm-up.

    python3 -m unittest discover -s tests
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import warm  # noqa: E402

CLANG = ('ninja -t msvc -e environment.x64 -- '
         '..\\..\\third_party\\llvm-build\\Release+Asserts\\bin\\clang-cl.exe /c ')


def diff(path, old, new, create=False):
    """A git-style diff of one file, old and new being lists of lines"""
    head = f'diff --git a/{path} b/{path}\n'
    if create:
        head += f'new file mode 100644\n--- /dev/null\n+++ b/{path}\n'
        return head + f'@@ -0,0 +1,{len(new)} @@\n' + ''.join(f'+{x}\n' for x in new)
    head += f'--- a/{path}\n+++ b/{path}\n'
    body = ''.join(f'-{x}\n' for x in old) + ''.join(f'+{x}\n' for x in new)
    return head + f'@@ -1,{len(old)} +1,{len(new)} @@\n' + body


@unittest.skipUnless(shutil.which('patch'), 'no GNU patch')
class ApplyTest(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tree = self.tmp / 'src'
        self.tree.mkdir()
        (self.tree / 'a.cc').write_text('one\n')
        (self.tree / 'b.cc').write_text('two\n')
        (self.tree / 'kept.h').write_text('Helium\n')
        self.zelium = self.tmp / 'zelium'
        self.windows = self.tmp / 'windows'
        for series in (self.zelium / 'patches', self.windows):
            series.mkdir(parents=True)

    def series(self, directory, patches):
        for name, text in patches.items():
            (directory / name).write_text(text)
        (directory / 'series').write_text(''.join(f'{name}\n' for name in patches))

    def test_file_by_file(self):
        self.series(self.zelium / 'patches', {
            # a.cc goes in; b.cc does not, so the part of the same patch for kept.h comes out
            # of kept.h only if kept.h's own sections fail.
            '1.patch': 'Preamble that is not a file\n' + diff('a.cc', ['one'], ['uno'])
                       + diff('b.cc', ['zwei'], ['deux']) + diff('new.cc', [], ['n'], create=True),
            '2.patch': diff('kept.h', ['Helium'], ['zelium']) + diff('kept.h', ['nope'], ['x']),
        })
        overlay = self.zelium / 'chromium' / 'dir'
        overlay.mkdir(parents=True)
        (overlay / 'added.cc').write_text('added\n')
        (self.zelium / 'chromium' / 'a.cc').write_text('clash\n')
        self.series(self.windows, {'w.patch': diff('a.cc', ['uno'], ['eins'])})

        report = warm.apply_zelium(self.tree, self.zelium, report_path=self.tmp / 'r.json',
                                   windows_patches=self.windows,
                                   windows_files=self.tmp / 'none')
        self.assertEqual((self.tree / 'a.cc').read_text(), 'eins\n')
        self.assertEqual((self.tree / 'b.cc').read_text(), 'two\n')
        self.assertEqual((self.tree / 'new.cc').read_text(), 'n\n')
        # One section of kept.h failed: the file is Helium's again, not half patched.
        self.assertEqual((self.tree / 'kept.h').read_text(), 'Helium\n')
        self.assertEqual((self.tree / 'dir' / 'added.cc').read_text(), 'added\n')
        applied = sorted((x['series'], x['file']) for x in report['applied'])
        self.assertEqual(applied, [('zelium', 'a.cc'), ('zelium', 'new.cc'),
                                   ('zelium-windows', 'a.cc')])
        skipped = sorted(x['file'] for x in report['skipped'])
        self.assertEqual(skipped, ['b.cc', 'kept.h'])
        self.assertEqual(report['new_files'], 1)
        self.assertEqual(report['clashing'], ['zelium: a.cc'])
        self.assertEqual(json.loads((self.tmp / 'r.json').read_text()), report)
        self.assertEqual(sorted(p.name for p in self.tree.rglob('*.orig')), [])

    def test_refuses_paths_outside_the_tree(self):
        self.series(self.zelium / 'patches', {'1.patch': diff('../x', ['a'], ['b'])})
        with self.assertRaises(warm.WarmError):
            warm.apply_zelium(self.tree, self.zelium, windows_patches=self.windows,
                              windows_files=self.tmp / 'none')

    def test_unsupported_sections_are_reported(self):
        rename = ('diff --git a/a.cc b/c.cc\nsimilarity index 100%\nrename from a.cc\n'
                  'rename to c.cc\n')
        self.series(self.zelium / 'patches', {'1.patch': rename})
        report = warm.apply_zelium(self.tree, self.zelium, windows_patches=self.windows,
                                   windows_files=self.tmp / 'none')
        self.assertEqual([x['why'] for x in report['skipped']], ['not a plain change of one file'])
        self.assertTrue((self.tree / 'a.cc').exists())


class PickTest(unittest.TestCase):

    def graph(self):
        steps = [
            {'output': 'chrome', 'rule': 'phony', 'inputs': ['chrome.exe', 'chrome.dll']},
            {'output': 'setup', 'rule': 'phony', 'inputs': ['setup.exe']},
            {'output': 'mini_installer', 'rule': 'phony', 'inputs': ['mini_installer.exe']},
            {'output': 'chrome.dll', 'rule': 'solink', 'command': 'lld-link /dll',
             'inputs': [f'obj/c/{n}.obj' for n in range(200)] + ['obj/c/x.res', 'obj/c/y.obj'],
             'extra_outputs': ['chrome.dll.lib']},
            {'output': 'chrome.exe', 'rule': 'link', 'command': 'lld-link',
             'inputs': ['obj/e/main.obj'], 'implicit_inputs': ['chrome.dll.lib']},
            {'output': 'setup.exe', 'rule': 'link', 'command': 'lld-link',
             'inputs': ['obj/s/setup.obj'], 'order_only_inputs': ['gen/s/res.h']},
            {'output': 'mini_installer.exe', 'rule': 'link', 'command': 'lld-link',
             'inputs': ['obj/m/mini.obj']},
            {'output': 'gen/s/res.h', 'rule': '__s_res___action', 'command': 'python3 x.py'},
            {'output': 'obj/c/x.res', 'rule': 'rc', 'command': 'rc.exe x.rc'},
            {'output': 'obj/c/y.obj', 'rule': 'asm', 'command': CLANG + 'y.S'},
            {'output': 'obj/e/main.obj', 'rule': 'cxx', 'command': CLANG + 'main.cc'},
            {'output': 'obj/s/setup.obj', 'rule': 'toolchain_cxx', 'command': CLANG + 's.cc'},
            {'output': 'obj/m/mini.obj', 'rule': 'cc', 'command': CLANG + 'm.c'},
            {'output': 'obj/u/unused.obj', 'rule': 'cxx', 'command': CLANG + 'u.cc'},
        ]
        steps += [{'output': f'obj/c/{n}.obj', 'rule': 'cxx', 'command': CLANG + f'{n}.cc'}
                  for n in range(200)]
        return io.StringIO(''.join(json.dumps(step) + '\n' for step in steps) + '\n')

    def test_shards_cover_every_compile_once(self):
        everything = []
        counts = None
        for shard in range(1, 6):
            mine, stats = warm.pick(self.graph(), shard, 5)
            everything += mine
            counts = counts or stats['shard_compiles']
            self.assertEqual(stats['shard_compiles'], counts)
            self.assertEqual(len(mine), counts[shard - 1])
        want = sorted([f'obj/c/{n}.obj' for n in range(200)]
                      + ['obj/e/main.obj', 'obj/s/setup.obj', 'obj/m/mini.obj'])
        self.assertEqual(sorted(everything), want)
        self.assertEqual(sum(counts), len(want))
        self.assertTrue(all(count > 20 for count in counts), counts)

    def test_stable(self):
        self.assertEqual(warm.shard_of('obj/c/1.obj', 12), warm.shard_of('obj/c/1.obj', 12))
        self.assertEqual(warm.pick(self.graph(), 3, 7), warm.pick(self.graph(), 3, 7))

    def test_refuses(self):
        with self.assertRaises(warm.WarmError):
            warm.pick(self.graph(), 0, 5)
        with self.assertRaises(warm.WarmError):
            warm.pick(self.graph(), 6, 5)
        with self.assertRaises(warm.WarmError):
            warm.pick(io.StringIO('{"output": "x", "rule": "phony"}\n'), 1, 2)


class NinjaTest(unittest.TestCase):

    def test_phony_target(self):
        with tempfile.TemporaryDirectory() as out:
            path = warm.write_ninja(out, ['obj/a b/x.obj', 'obj/c$d/y:z.obj'])
            self.assertEqual(path.read_text(), 'include build.ninja\n'
                             'build zelium_warm: phony $\n    obj/a$ b/x.obj $\n'
                             '    obj/c$$d/y$:z.obj\n')


if __name__ == '__main__':
    unittest.main()
