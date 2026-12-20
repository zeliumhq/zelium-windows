# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/thinlto.py, the linker's ThinLTO cache between builds.

    python3 -m unittest discover -s tests

Needs zstd on PATH.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import thinlto  # noqa: E402

SLOT = 'win-x64-official.thinlto'

TOOLCHAIN = '''\
rule cxx
  command = ninja -t msvc -e environment.x64 -- clang-cl.exe /c ${in}
rule link
  command = "C:\\\\hostedtoolcache\\\\windows\\\\Python\\\\3.12.10\\\\x64\\\\python.exe" ../../build/toolchain/win/tool_wrapper.py link-wrapper environment.x64 False lld-link.exe /nologo /OUT:${output} @${output}.rsp
  description = LINK ${output}
  rspfile = ${output}.rsp
  rspfile_content = ${in_newline} ${libs} ${solibs} ${ldflags}
rule solink
  command = "C:\\\\hostedtoolcache\\\\windows\\\\Python\\\\3.12.10\\\\x64\\\\python.exe" ../../build/toolchain/win/tool_wrapper.py link-wrapper environment.x64 False lld-link.exe /nologo /DLL /OUT:${output} @${output}.rsp
  description = LINK(DLL) ${output}
  rspfile = ${output}.rsp
  rspfile_content = ${in_newline} ${libs} ${solibs} ${ldflags}
'''

CHROME_DLL = '''\
build ./chrome.dll ./chrome.dll.lib ./chrome.dll.pdb: solink obj/chrome/chrome_dll/a.obj || obj/base/base.stamp
  ldflags = /lldltocache:thinlto-cache /lldltocachepolicy:cache_size=10% /opt:lldlto=2 /TIMESTAMP:{stamp}
  libs = advapi32.lib
  output_extension = .dll
'''

CHROME_EXE = '''\
build ./chrome.exe ./chrome.exe.pdb: link obj/chrome/chrome_initial/a.obj
  ldflags = /lldltocache:thinlto-cache /TIMESTAMP:{stamp}
  libs = kernel32.lib
'''


def make_tree(root, stamp='1765000000', python='3.12.10', ldflag='/opt:lldlto=2'):
    """A source tree with what salt reads; returns its out\\Default"""
    out = root / 'src' / 'out' / 'Default'
    (out / 'obj' / 'chrome').mkdir(parents=True)
    llvm = root / 'src' / 'third_party' / 'llvm-build' / 'Release+Asserts'
    llvm.mkdir(parents=True)
    (llvm / 'cr_build_revision').write_text('llvmorg-22-init-1234-abcdef-1\n')
    (out / 'toolchain.ninja').write_text(TOOLCHAIN.replace('3.12.10', python))
    (out / 'obj' / 'chrome' / 'chrome_dll.ninja').write_text(
        CHROME_DLL.format(stamp=stamp).replace('/opt:lldlto=2', ldflag))
    (out / 'obj' / 'chrome' / 'chrome_initial.ninja').write_text(CHROME_EXE.format(stamp=stamp))
    return out


def entry(n):
    return f'llvmcache-{n:040X}'


def write_entries(out, names, data=None):
    cache = out / thinlto.CACHE_DIR
    cache.mkdir(exist_ok=True)
    for name in names:
        (cache / name).write_bytes(data or name.encode() * 10)


def read(path, when=None):
    """What lld-link does on Windows when it reads an entry: sets its access time"""
    when = time.time() if when is None else when
    info = os.stat(path)
    os.utime(path, (when, info.st_mtime))


def members(archive):
    data = subprocess.run(['zstd', '-q', '-d', '-c', str(archive)], check=True,
                          capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tar:
        return [member.name for member in tar.getmembers()]


def quietly(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as stream:
        function(*args)
    return stream.getvalue()


@unittest.skipUnless(shutil.which('zstd'), 'no zstd')
class ThinltoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(thinlto, 'lld_sets_access_times', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        environ = mock.patch.dict(os.environ, GITHUB_OUTPUT='', HELIUM_KEY='0.23.0.1-0123456789ab')
        environ.start()
        self.addCleanup(environ.stop)

    def test_refuse_unscoped_cache(self):
        out = make_tree(self.tmp / 'build')
        for key in (None, '', '0.23.0.1', '0.23.0.1-0123456789ab\n', '0.23.0.1-0123456789az'):
            with self.subTest(key=key), mock.patch.dict(os.environ):
                if key is None:
                    os.environ.pop('HELIUM_KEY')
                else:
                    os.environ['HELIUM_KEY'] = key
                with self.assertRaisesRegex(thinlto.Refused, 'Helium version and revision'):
                    thinlto.salt(out)

    def test_salt(self):
        one = thinlto.salt(make_tree(self.tmp / 'a'))
        # Another build date and another Python for the wrapper: the same configuration.
        self.assertEqual(one, thinlto.salt(make_tree(self.tmp / 'b', stamp='1766000000',
                                                     python='3.12.11')))
        with mock.patch.dict(os.environ, {'HELIUM_KEY': '0.23.4.1-0123456789ab'}):
            self.assertNotEqual(one, thinlto.salt(self.tmp / 'a/src/out/Default'))
        # Another code generation flag: another salt.
        self.assertNotEqual(one, thinlto.salt(make_tree(self.tmp / 'c', ldflag='/opt:lldlto=3')))
        reordered = make_tree(self.tmp / 'order', ldflag='/opt:lldlto=2 /call-graph-profile-sort:no')
        self.assertNotEqual(one, thinlto.salt(reordered))
        out = make_tree(self.tmp / 'd')
        (out / 'obj' / 'chrome' / 'chrome_dll.ninja').unlink()
        with self.assertRaises(thinlto.Refused):
            thinlto.salt(out)

    def test_parallel_scan_preserves_link_rules(self):
        out = make_tree(self.tmp / 'scan')
        expected = thinlto.salt(out)
        obj = out / 'obj'
        for i in range(72):
            (obj / f'other{i}.ninja').write_bytes(b'build other: cxx input.cc\n')
        dll = obj / 'chrome/chrome_dll.ninja'
        data = dll.read_text().replace('\n', '\r\n').encode()
        dll.write_bytes(data)
        self.assertEqual(expected, thinlto.salt(out))
        (obj / 'duplicate.ninja').write_bytes(data)
        with self.assertRaisesRegex(thinlto.Refused, 'two link edges'):
            thinlto.salt(out)

    def test_stages_pack_restore(self):
        out = make_tree(self.tmp / 'build')
        restored = [entry(n) for n in range(6)]
        write_entries(out, restored)
        quietly(thinlto.mark, out)
        # Stage 1 links chrome.dll: it reads two entries and writes one.
        read(out / thinlto.CACHE_DIR / restored[0])
        read(out / thinlto.CACHE_DIR / restored[1])
        write_entries(out, [entry(100)])
        quietly(thinlto.note, out)
        # Stage 2 (its unpacking sets every time anew, mark sets them back) links chrome.exe.
        for name in os.listdir(out / thinlto.CACHE_DIR):
            os.utime(out / thinlto.CACHE_DIR / name)
        quietly(thinlto.mark, out)
        read(out / thinlto.CACHE_DIR / restored[2])
        archive = self.tmp / 'thinlto.tar.zst'
        log = quietly(thinlto.pack, out, archive, SLOT)
        self.assertIn('4 read or written by this build (3 read and not written again)', log)
        self.assertEqual(members(archive), [thinlto.META, restored[0], restored[1], restored[2],
                                            entry(100)])
        quietly(thinlto.check, archive, SLOT)
        with self.assertRaises(thinlto.Refused):
            quietly(thinlto.check, archive, 'win-x64-official.other')

        # The next build: same configuration, another build date.
        later = make_tree(self.tmp / 'later', stamp='1767000000')
        quietly(thinlto.restore, archive, SLOT, later)
        self.assertEqual(sorted(os.listdir(later / thinlto.CACHE_DIR)),
                         [restored[0], restored[1], restored[2], entry(100)])
        sha = thinlto.sha256_file(archive)
        self.assertEqual(thinlto.read_base(later), f'restored {sha}')

        # Another configuration: nothing unpacked, and the build is cold.
        other = make_tree(self.tmp / 'other', ldflag='/opt:lldlto=3')
        log = quietly(thinlto.restore, archive, SLOT, other)
        self.assertIn('Not restored', log)
        self.assertFalse((other / thinlto.CACHE_DIR).exists())
        self.assertEqual(thinlto.read_base(other), 'cold')

    def test_pack_without_mark(self):
        out = make_tree(self.tmp / 'build')
        write_entries(out, [entry(1)])
        with self.assertRaises(thinlto.Refused):
            quietly(thinlto.pack, out, self.tmp / 'a.tar.zst', SLOT)

    def test_pack_refuses_an_archive_over_the_cap(self):
        out = make_tree(self.tmp / 'build')
        quietly(thinlto.mark, out)
        write_entries(out, [entry(1)], os.urandom(4096))
        archive = self.tmp / 'a.tar.zst'
        with mock.patch.object(thinlto, 'MAX_ARCHIVE', 1024):
            with self.assertRaises(thinlto.Refused):
                quietly(thinlto.pack, out, archive, SLOT)
        self.assertFalse(archive.exists())

    def test_check_refuses_other_members(self):
        archive = self.tmp / 'bad.tar.zst'
        meta = json.dumps({'format': thinlto.FORMAT, 'slot': SLOT, 'salt': '0' * 64,
                           'entries': 1, 'bytes': 3}).encode()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as tar:
            for name, data in ((thinlto.META, meta), ('..\\evil.dll', b'abc')):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        archive.write_bytes(subprocess.run(['zstd', '-q', '-c'], input=raw.getvalue(),
                                           capture_output=True, check=True).stdout)
        with self.assertRaises(thinlto.Refused):
            quietly(thinlto.check, archive, SLOT)

    def test_check_refuses_sparse_members(self):
        # A PAX sparse file: 3 bytes in the archive, 1000 once unpacked.
        name = entry(1)
        meta = json.dumps({'format': thinlto.FORMAT, 'slot': SLOT, 'salt': '0' * 64,
                           'entries': 1, 'bytes': 1000}).encode()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w', format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo(thinlto.META)
            info.size = len(meta)
            tar.addfile(info, io.BytesIO(meta))
            info = tarfile.TarInfo(name)
            info.size = 3
            info.pax_headers = {'GNU.sparse.major': '0', 'GNU.sparse.minor': '1',
                                'GNU.sparse.name': name, 'GNU.sparse.realsize': '1000',
                                'GNU.sparse.map': '0,3'}
            tar.addfile(info, io.BytesIO(b'abc'))
        archive = self.tmp / 'sparse.tar.zst'
        archive.write_bytes(subprocess.run(['zstd', '-q', '-c'], input=raw.getvalue(),
                                           capture_output=True, check=True).stdout)
        with self.assertRaises(thinlto.Refused):
            quietly(thinlto.check, archive, SLOT)

    def test_before_build(self):
        out = make_tree(self.tmp / 'build')
        write_entries(out, [entry(1), entry(2)])
        quietly(thinlto.mark, out)
        read(out / thinlto.CACHE_DIR / entry(1))
        archive = self.tmp / 'restore.tar.zst'
        quietly(thinlto.pack, out, archive, SLOT)

        # Not the archive the stage action verified: nothing unpacked, a cold build.
        sha = thinlto.sha256_file(archive)
        swapped = make_tree(self.tmp / 'swapped')
        shutil.copy(archive, self.tmp / 'copy.tar.zst')
        log = quietly(thinlto.before_build, swapped, {
            'ZELIUM_THINLTO_SLOT': SLOT, 'ZELIUM_THINLTO_ARCHIVE': str(self.tmp / 'copy.tar.zst'),
            'ZELIUM_THINLTO_SHA256': '0' * 64})
        self.assertIn('not the one the stage action verified', log)
        self.assertFalse((swapped / thinlto.CACHE_DIR).exists())
        self.assertEqual(thinlto.read_base(swapped), 'cold')

        fresh = make_tree(self.tmp / 'fresh')
        environ = {'ZELIUM_THINLTO_SLOT': SLOT, 'ZELIUM_THINLTO_ARCHIVE': str(archive),
                   'ZELIUM_THINLTO_SHA256': sha.upper(), 'ZELIUM_THINLTO_MARK': 'true'}
        quietly(thinlto.before_build, fresh, environ)
        self.assertFalse(archive.exists())
        self.assertEqual(os.listdir(fresh / thinlto.CACHE_DIR), [entry(1)])
        self.assertTrue(thinlto.read_base(fresh).startswith('restored '))
        self.assertIsNotNone(thinlto.load_state(fresh))
        # A later stage: the base stays what the first one restored.
        base = thinlto.read_base(fresh)
        quietly(thinlto.before_build, fresh, {**environ, 'ZELIUM_THINLTO_ARCHIVE': ''})
        self.assertEqual(thinlto.read_base(fresh), base)

        # No archive: a cold build. No slot: nothing at all.
        cold = make_tree(self.tmp / 'cold')
        quietly(thinlto.before_build, cold, {'ZELIUM_THINLTO_SLOT': SLOT})
        self.assertEqual(thinlto.read_base(cold), 'cold')
        self.assertIsNone(thinlto.load_state(cold))
        off = make_tree(self.tmp / 'off')
        quietly(thinlto.before_build, off, {})
        self.assertFalse((off / thinlto.BASE_FILE).exists())

        # A bad slot warns and leaves the build alone.
        log = quietly(thinlto.before_build, off, {'ZELIUM_THINLTO_SLOT': 'a/b'})
        self.assertIn('::warning title=ThinLTO cache::', log)

    def test_check_verdict(self):
        out = make_tree(self.tmp / 'build')
        write_entries(out, [entry(1), entry(2)])
        (out / 'chrome.dll').write_bytes(b'MZ warm')
        check = self.tmp / 'check'
        quietly(thinlto.aside, out, check)
        self.assertFalse((out / 'chrome.dll').exists())
        self.assertFalse((out / thinlto.CACHE_DIR).exists())
        # The link without the cache writes the same entry and the same binary.
        write_entries(out, [entry(1)])
        (out / 'chrome.dll').write_bytes(b'MZ warm')
        self.assertIn('result=identical', quietly(thinlto.verdict, check, out))
        # Even with identical DLLs, an empty or incomplete comparison proves nothing.
        (out / thinlto.CACHE_DIR / entry(1)).unlink()
        self.assertIn('result=differ', quietly(thinlto.verdict, check, out))
        write_entries(out, [entry(3)])
        self.assertIn('result=differ', quietly(thinlto.verdict, check, out))
        (out / thinlto.CACHE_DIR / entry(3)).unlink()
        write_entries(out, [entry(1)])
        # Another entry's bytes differ.
        write_entries(out, [entry(2)], b'other')
        self.assertIn('result=differ', quietly(thinlto.verdict, check, out))
        # The binary differs.
        write_entries(out, [entry(2)])
        (out / 'chrome.dll').write_bytes(b'MZ cold')
        log = quietly(thinlto.verdict, check, out)
        self.assertIn('result=differ', log)
        self.assertIn('binary=differ', log)

        quietly(thinlto.put_back, check, out)
        self.assertEqual((out / 'chrome.dll').read_bytes(), b'MZ warm')
        self.assertEqual(sorted(os.listdir(out / thinlto.CACHE_DIR)), [entry(1), entry(2)])

    def test_warning_cannot_start_a_command(self):
        self.assertEqual(thinlto.escape('a\n::error::b%'), 'a%0A::error::b%25')

    def test_cli(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(thinlto.main(['thinlto.py', 'pack', 'a', 'b']), 2)
            self.assertEqual(thinlto.main(['thinlto.py', 'check', 'a', 'bad/slot']), 2)
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(thinlto.main(['thinlto.py', 'note', str(self.tmp)]), 1)
        self.assertIn('::warning title=ThinLTO cache::', stream.getvalue())


if __name__ == '__main__':
    unittest.main()
