# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/packaging.py: the binaries a signed release sets aside, the packages
made of the signed ones, and the unsigned packages that refuse a fast installer archive. The
tools of the source tree (7z, makensis, resedit) are replaced: only the bookkeeping runs.

    python3 -m unittest discover -s tests
"""

import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import CI_DIR  # noqa: E402

try:
    from zelium_windows import packaging  # noqa: E402
except ImportError:  # no helium-windows or CI package checked out
    packaging = None

VERSION = '144.0.7559.97'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@unittest.skipIf(packaging is None or not (CI_DIR / 'zelium_ci').is_dir(),
                 'no helium-windows or zelium CI package')
class PackagingTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.out = self.temp / 'out'
        self.args(fast=False)
        self.stagings = []

    def args(self, fast, cpu='x64'):
        text = f'is_official_build=true\ntarget_cpu="{cpu}"\n'
        if fast is not None:
            text += f'fast_archive_compression={"true" if fast else "false"}\n'
        write(self.out / 'args.gn', text.encode())

    def stage(self, build_outputs, seven_zip, arch=None):
        """release.stage_build's layout: the portable files, the payload, setup.exe"""
        del build_outputs, seven_zip, arch
        work = self.temp / f'signing-{len(self.stagings)}'
        write(work / 'portable' / 'chrome.exe', b'chrome.exe')
        write(work / 'portable' / 'chrome.dll', b'chrome.dll')
        write(work / 'portable' / 'helium_update_helper.exe', b'helper')
        write(work / 'portable' / 'locales' / 'en-US.pak', b'not a binary')
        write(work / 'payload' / 'Helium-bin' / 'chrome.exe', b'chrome.exe')
        write(work / 'payload' / 'Helium-bin' / VERSION / 'chrome.dll', b'chrome.dll')
        write(work / 'payload' / 'Helium-bin' / VERSION / 'chrome_elf.dll', b'chrome_elf.dll')
        write(work / 'setup.exe', b'setup.exe')
        write(work / 'unsigned-mini-installer.exe', b'mini')
        self.stagings.append(work)
        return work

    def patches(self):
        return (mock.patch.object(packaging.release, 'stage_build', side_effect=self.stage),
                mock.patch.object(packaging, '_seven_zip', return_value=Path('7z')),
                mock.patch('builtins.print'))

    def prepare(self):
        output = self.temp / 'unsigned-pe'
        stage, seven_zip, printed = self.patches()
        with stage, seven_zip, printed:
            packaging.prepare_signing(self.out, output, 'x64')
        return output

    def sign(self, unsigned, *, vmp=True):
        """What the sign job does, without signtool: a changed copy of each binary"""
        signed = self.temp / 'signed-pe'
        for path in sorted(unsigned.rglob('*')):
            if path.is_file():
                write(signed / path.relative_to(unsigned), b'signed ' + path.read_bytes())
        if vmp:
            write(signed / 'vmp' / 'chrome.exe.sig', b'exe sig')
            write(signed / 'vmp' / 'chrome.dll.sig', b'dll sig')
        return signed

    def repack(self, signed):
        output = self.temp / 'repacked'
        made = {}

        def build(work, build_outputs, seven_zip):
            del build_outputs, seven_zip
            made['portable'] = packaging.release.inventory(work / 'portable')
            made['payload'] = packaging.release.inventory(work / 'payload')
            artifacts = work / 'artifacts'
            files = tuple(write(artifacts / f'zelium_{VERSION}-0123abcd_x64-{kind}', kind.encode())
                          for kind in ('installer.exe', 'mini-installer.exe', 'windows.zip'))
            return files, artifacts

        stage, seven_zip, printed = self.patches()
        with stage, seven_zip, printed, \
                mock.patch.object(packaging, '_build_staged_packages', side_effect=build), \
                mock.patch.object(packaging, 'verify_packages') as verify, \
                mock.patch.object(packaging.release, 'verify_packages') as upstream:
            packaging.repack(self.out, signed, output, 'x64')
        # Upstream's check extracts the whole NSIS installer, which 7-Zip cannot do for zelium's.
        upstream.assert_not_called()
        made['expected'] = verify.call_args[0][5]
        return output, made

    def test_the_binaries_to_sign_once_each(self):
        output = self.prepare()
        found = sorted(path.relative_to(output).as_posix() for path in output.rglob('*')
                       if path.is_file())
        names = {'chrome.exe': b'chrome.exe', 'chrome.dll': b'chrome.dll',
                 'helium_update_helper.exe': b'helper', 'chrome_elf.dll': b'chrome_elf.dll',
                 'setup.exe': b'setup.exe'}
        self.assertEqual(found, sorted(f'{digest(data)}/{name}' for name, data in names.items()))
        # The staging directory is gone, and nothing but binaries was set aside.
        self.assertFalse(self.stagings[0].exists())
        self.assertNotIn('en-US.pak', ' '.join(found))

    def test_the_output_must_be_new(self):
        (self.temp / 'unsigned-pe').mkdir()
        with self.assertRaises(FileExistsError):
            self.prepare()

    def test_the_packages_of_the_signed_binaries(self):
        signed = self.sign(self.prepare())
        output, made = self.repack(signed)
        self.assertEqual(sorted(path.name for path in output.iterdir()),
                         [f'zelium_{VERSION}-0123abcd_x64-{kind}'
                          for kind in ('installer.exe', 'mini-installer.exe', 'windows.zip')])
        self.assertEqual(made['portable']['chrome.exe'], digest(b'signed chrome.exe'))
        self.assertEqual(made['portable']['helium_update_helper.exe'], digest(b'signed helper'))
        self.assertEqual(made['portable']['locales/en-US.pak'], digest(b'not a binary'))
        self.assertEqual(made['payload'][f'Helium-bin/{VERSION}/chrome_elf.dll'],
                         digest(b'signed chrome_elf.dll'))
        # The VMP signatures beside chrome.exe and in the payload's version directory.
        self.assertEqual(made['portable']['chrome.exe.sig'], digest(b'exe sig'))
        self.assertEqual(made['payload'][f'Helium-bin/{VERSION}/chrome.dll.sig'], digest(b'dll sig'))
        self.assertEqual(made['expected']['setup'], digest(b'signed setup.exe'))
        self.assertEqual(made['expected']['portable'], made['portable'])
        self.assertFalse(any(work.exists() for work in self.stagings))

    def test_without_vmp_signatures(self):
        _, made = self.repack(self.sign(self.prepare(), vmp=False))
        self.assertNotIn('chrome.exe.sig', made['portable'])

    def test_every_binary_needs_its_signed_file(self):
        signed = self.sign(self.prepare())
        missing, = signed.glob('*/chrome_elf.dll')
        missing.unlink()
        with self.assertRaisesRegex(ValueError, 'chrome_elf.dll .* not one of the binaries'):
            self.repack(signed)

    def test_every_signed_file_is_used(self):
        signed = self.sign(self.prepare())
        write(signed / digest(b'other') / 'other.dll', b'signed other')
        with self.assertRaisesRegex(ValueError, 'signed binaries this build does not have'):
            self.repack(signed)

    def test_a_binary_of_another_build_is_not_used(self):
        """A signed file goes only where the unsigned file of its digest and name was"""
        signed = self.sign(self.prepare())
        exe, = signed.glob('*/chrome.exe')
        exe.rename(exe.parent / 'chrome_proxy.exe')
        with self.assertRaises(ValueError):
            self.repack(signed)

    def test_nothing_else_in_the_signed_binaries(self):
        for relative in ('notes.txt', 'vmp/other.sig', f'{"0" * 64}/readme.txt', 'chrome.exe',
                         f'{"0" * 64}/sub/chrome.exe'):
            with self.subTest(relative=relative):
                signed = self.temp / 'odd'
                write(signed / relative, b'x')
                with self.assertRaises(ValueError):
                    packaging.signed_binaries(signed)
                shutil.rmtree(signed)

    def test_some_vmp_signatures_are_not_enough(self):
        signed = self.temp / 'signed'
        write(signed / 'vmp' / 'chrome.exe.sig', b'x')
        with self.assertRaisesRegex(ValueError, 'some VMP signatures but not all'):
            packaging.signed_binaries(signed)

    def test_unsigned_packages_refuse_a_fast_installer_archive(self):
        """An unsigned release never ships the archive 7-Zip's fastest setting made"""
        self.args(fast=True)
        self.assertTrue(packaging.fast_archive_compression(self.out))
        with mock.patch.object(packaging, 'create_packages') as create, \
                mock.patch.object(packaging, 'write_checksums') as checksums:
            with self.assertRaisesRegex(ValueError, 'fast_archive_compression'):
                packaging.package(self.out, self.temp / 'packages', 'x64')
        create.assert_not_called()
        checksums.assert_not_called()

    def test_unsigned_packages_of_a_full_installer_archive(self):
        for fast in (False, None):
            with self.subTest(fast=fast):
                self.args(fast=fast)
                self.assertFalse(packaging.fast_archive_compression(self.out))
                with mock.patch.object(packaging, 'create_packages',
                                       return_value=('a', 'b', 'c')) as create, \
                        mock.patch.object(packaging, 'write_checksums') as checksums:
                    packaging.package(self.out, self.temp / 'packages', 'x64')
                create.assert_called_once()
                checksums.assert_called_once_with(('a', 'b', 'c'), mock.ANY, 'x64')

    def test_a_signed_release_repacks_a_fast_installer_archive(self):
        self.args(fast=True)
        output, _ = self.repack(self.sign(self.prepare()))
        self.assertEqual(len(list(output.iterdir())), 3)

    def test_the_full_compression_when_repacking(self):
        """repack's own installer archive: fast=False, whatever the build had"""
        calls = []

        class Archive:
            GetLZMAExec = None

            @staticmethod
            def CompressUsingLZMA(*args, **kwargs):  # pylint: disable=invalid-name
                calls.append((args, kwargs))

        work = self.stage(None, None)
        with mock.patch.object(packaging.subprocess, 'run'), \
                mock.patch.object(packaging.release, 'load_chromium_tool', return_value=Archive), \
                mock.patch.object(packaging.release, 'rebuild_mini_installer'), \
                mock.patch.object(packaging, 'create_packages', return_value=('a', 'b', 'c')):
            packaging._build_staged_packages(work, self.out, Path('7z'))  # pylint: disable=protected-access
        (args, kwargs), = calls
        self.assertEqual(args[3:], (True, False))
        self.assertEqual(kwargs, {'strip_time': True})

    def test_the_architecture_is_checked(self):
        self.args(fast=False, cpu='arm64')
        with self.assertRaisesRegex(ValueError, 'the build is arm64, not x64'):
            packaging.package(self.out, self.temp / 'packages', 'x64')


class FakeSevenZip:
    """subprocess.run for `7z x`: writes entries (relative path: bytes) to the -o directory"""

    def __init__(self, entries):
        self.entries = entries
        self.commands = []

    def __call__(self, command, check=False):
        self.commands.append((command, check))
        directory = Path(next(arg[2:] for arg in command if arg.startswith('-o')))
        for relative, data in self.entries.items():
            write(directory / relative, data)


@unittest.skipIf(packaging is None or not (CI_DIR / 'zelium_ci').is_dir(),
                 'no helium-windows or zelium CI package')
class NsisInstallerTest(unittest.TestCase):
    """The package check of the NSIS installer, which extracts only setup.exe and helium.7z"""

    SETUP = '$TEMP/zelium_install/setup.exe'
    ARCHIVE = '$TEMP/zelium_install/helium.7z'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.expected = {'setup': digest(b'signed setup.exe'), 'archive': digest(b'archive')}

    def verify(self, entries):
        seven_zip = FakeSevenZip(entries)
        with mock.patch.object(packaging.subprocess, 'run', side_effect=seven_zip):
            packaging.verify_nsis_installer(Path('installer.exe'), self.temp, Path('7z'),
                                            self.expected)
        return seven_zip.commands

    def test_both_files_of_the_signed_inputs(self):
        (command, check), = self.verify({self.SETUP: b'signed setup.exe',
                                          self.ARCHIVE: b'archive'})
        self.assertTrue(check)
        self.assertEqual(command[:3], ['7z', 'x', 'installer.exe'])
        # Never the whole installer, whose compressed bitmaps 7-Zip cannot extract.
        self.assertEqual(sorted(arg for arg in command if arg.startswith('-i')),
                         ['-ir!helium.7z', '-ir!setup.exe'])
        self.assertIn('-aou', command)

    def test_a_file_that_is_not_the_signed_input(self):
        for entries, name in (({self.SETUP: b'unsigned setup.exe', self.ARCHIVE: b'archive'},
                               'setup.exe'),
                              ({self.SETUP: b'signed setup.exe', self.ARCHIVE: b'other'},
                               'helium.7z')):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, f'NSIS {name} differs'):
                    self.verify(entries)
                shutil.rmtree(self.temp / 'nsis')

    def test_a_missing_file(self):
        for entries in ({self.SETUP: b'signed setup.exe'}, {self.ARCHIVE: b'archive'}, {}):
            with self.subTest(entries=sorted(entries)):
                with self.assertRaisesRegex(ValueError, 'want one setup.exe and one helium.7z'):
                    self.verify(entries)
                shutil.rmtree(self.temp / 'nsis')

    def test_a_file_twice(self):
        """-aou renames a second entry of the same path; another directory keeps the name"""
        for extra in ('$TEMP/zelium_install/setup_1.exe', '$PLUGINSDIR/helium.7z'):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, 'want one setup.exe and one helium.7z'):
                    self.verify({self.SETUP: b'signed setup.exe', self.ARCHIVE: b'archive',
                                 extra: b'archive'})
                shutil.rmtree(self.temp / 'nsis')

    def test_a_failed_extraction(self):
        failed = subprocess.CalledProcessError(2, ['7z'])
        with mock.patch.object(packaging.subprocess, 'run', side_effect=failed):
            with self.assertRaises(subprocess.CalledProcessError):
                packaging.verify_nsis_installer(Path('installer.exe'), self.temp, Path('7z'),
                                                self.expected)

    def test_the_other_packages_as_upstream_checks_them(self):
        work = self.temp / 'work'
        write(work / 'helium.packed.7z', b'archive')
        expected = {'payload': {'a': 'b'}, 'portable': {'c': 'd'}, 'setup': 'e'}
        release = packaging.release
        with mock.patch.object(release, 'verify_mini_installer') as mini, \
                mock.patch.object(release, 'verify_nsis_installer') as upstream, \
                mock.patch.object(packaging, 'verify_nsis_installer') as nsis, \
                mock.patch.object(release, 'verify_portable_zip') as portable, \
                mock.patch('builtins.print'):
            packaging.verify_packages(work, Path('7z'), Path('i.exe'), Path('m.exe'),
                                      Path('p.zip'), expected)
        full = {**expected, 'archive': digest(b'archive')}
        self.assertEqual(mini.call_args[0][::2], (Path('m.exe'), Path('7z')))
        self.assertEqual(mini.call_args[0][3], full)
        self.assertEqual(nsis.call_args[0][::2], (Path('i.exe'), Path('7z')))
        self.assertEqual(nsis.call_args[0][3], full)
        portable.assert_called_once_with(Path('p.zip'), full)
        upstream.assert_not_called()
        # The temporary directory of the checks is gone.
        self.assertEqual(sorted(path.name for path in work.iterdir()), ['helium.packed.7z'])

    def test_the_checks_of_upstream(self):
        """verify_packages runs each of upstream's checks, its own NSIS one in place of
        upstream's: a check that helium-windows adds to release.verify_packages fails this"""
        names = {name for name in packaging.release.verify_packages.__code__.co_names
                 if name.startswith('verify_')}
        self.assertEqual(names, {'verify_mini_installer', 'verify_nsis_installer',
                                 'verify_portable_zip'})


class NoSigningCodeTest(unittest.TestCase):

    def test_the_build_code_cannot_sign(self):
        """Signing lives in the sign action, which runs no build code: nothing the build jobs run
        knows a signing credential"""
        for path in (ROOT_DIR / 'zelium_windows' / 'packaging.py', ROOT_DIR / 'package.py',
                     ROOT_DIR / 'build.py'):
            text = path.read_text(encoding='utf-8')
            for word in ('signtool', 'AZURE_', 'WINDOWS_PFX', 'EVS_', 'castlabs'):
                with self.subTest(file=path.name, word=word):
                    self.assertNotIn(word, text)


if __name__ == '__main__':
    unittest.main()
