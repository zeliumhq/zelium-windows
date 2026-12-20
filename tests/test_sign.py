# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of .github/actions/sign/sign.py, which signs in a job that runs no build code: it signs
exactly the files it was given, checked against their digests, and writes nothing else. signtool
and castLabs' client are stand-ins that record what they were asked.

    python3 -m unittest discover -s tests
"""

import hashlib
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import CI_DIR  # noqa: E402

SIGN = ROOT_DIR / '.github' / 'actions' / 'sign' / 'sign.py'
TAG = '144.0.7559.97-0123abcd'
KINDS = ('installer.exe', 'mini-installer.exe', 'windows.zip')

FAKE_SIGNTOOL = '''\
#!/bin/sh
echo "$*" >> "$SIGNTOOL_LOG"
if [ "$1" = sign ]; then
  for arg in "$@"; do
    case "$arg" in
      *.exe | *.dll) printf ' signed' >> "$arg" ;;
    esac
  done
fi
'''

FAKE_VMP = '''\
import sys
args = [arg for arg in sys.argv[1:] if arg not in ('-n', 'sign')]
if args[0] == '--intermediate':
    open(args[1] + '.sig', 'w').write('intermediate ' + open(args[1]).read())
else:
    open(args[1], 'w').write('final ' + open(args[0]).read())
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless((CI_DIR / 'zelium_ci' / '__main__.py').is_file(), 'no zelium CI package')
@unittest.skipIf(os.name == 'nt', 'POSIX stand-ins for signtool')
class SignTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.input = self.temp / 'input'
        self.output = self.temp / 'output'
        self.log = self.temp / 'signtool.log'
        tool = self.temp / 'kits' / 'Windows Kits' / '10' / 'bin' / '10.0.26100.0' / 'x64' / 'signtool.exe'
        tool.parent.mkdir(parents=True)
        tool.write_text(FAKE_SIGNTOOL)
        tool.chmod(0o755)
        vmp = self.temp / 'site' / 'castlabs_evs'
        vmp.mkdir(parents=True)
        (vmp / '__init__.py').write_text('')
        (vmp / 'vmp.py').write_text(FAKE_VMP)
        self.pfx = self.temp / 'signing.pfx'
        self.pfx.write_bytes(b'pfx')

    def run_sign(self, what, *, pfx=True, **env):
        environ = {'PATH': os.environ['PATH'], 'ZELIUM_CI': str(CI_DIR),
                   'ProgramFiles(x86)': str(self.temp / 'kits'), 'SIGNTOOL_LOG': str(self.log),
                   'PYTHONPATH': str(self.temp / 'site'), **env}
        if pfx:
            environ.update(WINDOWS_PFX_PATH=str(self.pfx), WINDOWS_PFX_PASSWORD='secret')
        return subprocess.run([sys.executable, str(SIGN), '--what', what, '--input', str(self.input),
                               '--output', str(self.output)],
                              env=environ, capture_output=True, text=True, check=False)

    def binaries(self, **files):
        for name, data in files.items():
            path = self.input / digest(data) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def packages(self, arch='x64', kinds=KINDS):
        self.input.mkdir(exist_ok=True)
        for kind in kinds:
            (self.input / f'zelium_{TAG}_{arch}-{kind}').write_bytes(kind.encode())

    def files(self, directory):
        return {path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob('*') if path.is_file()}

    def test_signs_each_binary_once_and_writes_nothing_else(self):
        self.binaries(**{'chrome.exe': b'exe', 'chrome.dll': b'dll',
                         'helium_update_helper.exe': b'helper', 'setup.exe': b'setup'})
        result = self.run_sign('binaries')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        found = self.files(self.output)
        self.assertEqual(found, {relative: data + b' signed'
                                 for relative, data in self.files(self.input).items()})
        log = self.log.read_text().splitlines()
        signs = [line for line in log if line.startswith('sign ')]
        self.assertEqual(len(signs), 2)
        helper, = [line for line in signs if '/d Zelium Update Helper' in line]
        self.assertIn('helium_update_helper.exe', helper)
        self.assertNotIn('chrome.exe', helper)
        self.assertTrue(all('/f ' in line and '/tr http' in line for line in signs))
        self.assertTrue(any(line.startswith('verify /pa /all /tw') for line in log))

    def test_vmp_signatures_after_authenticode(self):
        self.binaries(**{'chrome.exe': b'exe', 'chrome.dll': b'dll', 'setup.exe': b'setup'})
        result = self.run_sign('binaries', EVS_PASSWD='x', EVS_ACCOUNT_NAME='y')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        found = self.files(self.output)
        self.assertEqual(found['vmp/chrome.dll.sig'], b'intermediate dll signed')
        self.assertEqual(found['vmp/chrome.exe.sig'], b'final exe signed')
        self.assertEqual(len(found), 5)

    def test_refuses_anything_but_checked_binaries(self):
        cases = {
            'a wrong digest': lambda: (self.input / ('0' * 64)).mkdir(parents=True) or
            (self.input / ('0' * 64) / 'chrome.exe').write_bytes(b'exe'),
            'not a binary': lambda: self.binaries(**{'notes.txt': b'text'}),
            'a file at the top': lambda: self.binaries(**{'chrome.exe': b'exe'}) or
            (self.input / 'chrome.dll').write_bytes(b'dll'),
            'nothing': lambda: self.input.mkdir(),
            'a link': lambda: self.binaries(**{'chrome.exe': b'exe'}) or
            (self.input / 'link').symlink_to(self.input),
        }
        for case, make in cases.items():
            with self.subTest(case=case):
                make()
                result = self.run_sign('binaries')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(self.log.exists())
                for path in (self.input, self.output):
                    subprocess.run(['rm', '-rf', str(path)], check=True)

    def test_signs_the_installers_and_lists_the_packages(self):
        self.packages()
        result = self.run_sign('installers')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        found = self.files(self.output)
        stem = f'zelium_{TAG}_x64'
        self.assertEqual(found[f'{stem}-installer.exe'], b'installer.exe signed')
        self.assertEqual(found[f'{stem}-mini-installer.exe'], b'mini-installer.exe signed')
        self.assertEqual(found[f'{stem}-windows.zip'], b'windows.zip')
        sums = ''.join(f'{digest(found[name])}  {name}\n'
                       for name in sorted(found) if name.startswith('zelium_'))
        self.assertEqual(found['SHA256SUMS-x64.txt'].decode(), sums)
        self.assertEqual(len(found), 4)
        sign, = [line for line in self.log.read_text().splitlines() if line.startswith('sign ')]
        self.assertIn('/d Zelium Installer', sign)
        self.assertNotIn('.zip', sign)
        # What the release's checks require of the artifact zelium-windows-<arch>.
        check = subprocess.run(
            [sys.executable, str(CI_DIR / 'zelium_ci'), 'release', 'verify-packages',
             '--platform', 'windows', '--dir', str(self.output), '--tag', TAG, '--arch', 'x64',
             '--no-attestations'], capture_output=True, text=True, check=False)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_refuses_anything_but_the_three_packages(self):
        cases = {
            'one missing': lambda: self.packages(kinds=KINDS[:2]),
            'another file': lambda: self.packages() or (self.input / 'notes.txt').write_text('x'),
            'two builds': lambda: self.packages() or self.packages(arch='arm64'),
        }
        for case, make in cases.items():
            with self.subTest(case=case):
                make()
                result = self.run_sign('installers')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(self.log.exists())
                for path in (self.input, self.output):
                    subprocess.run(['rm', '-rf', str(path)], check=True)

    def test_vmp_only_for_the_binaries(self):
        self.packages()
        result = self.run_sign('installers', EVS_PASSWD='x')
        self.assertEqual(result.returncode, 1)
        self.assertIn('only for the binaries', result.stdout + result.stderr)

    def test_without_credentials_the_files_pass_unsigned(self):
        self.binaries(**{'chrome.exe': b'exe'})
        result = self.run_sign('binaries', pfx=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(self.output), self.files(self.input))
        self.assertIn('no Authenticode credentials', result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_half_an_azure_configuration_fails(self):
        self.binaries(**{'chrome.exe': b'exe'})
        result = self.run_sign('binaries', pfx=False, AZURE_TENANT_ID='t', AZURE_CLIENT_ID='c')
        self.assertEqual(result.returncode, 1)
        self.assertIn('half configured', result.stdout + result.stderr)

    def test_the_output_must_be_new(self):
        self.binaries(**{'chrome.exe': b'exe'})
        self.output.mkdir()
        self.assertEqual(self.run_sign('binaries').returncode, 1)

    def test_imports_nothing_of_the_build(self):
        text = SIGN.read_text(encoding='utf-8')
        imports = {line.split()[1].split('.')[0] for line in text.splitlines()
                   if line.startswith(('import ', 'from '))}
        self.assertEqual(imports, {'argparse', 'hashlib', 'json', 'os', 're', 'shutil',
                                   'subprocess', 'sys', 'tempfile', 'pathlib', 'zelium_ci'})
        code = '\n'.join(line.split('#', 1)[0] for line in text.split('"""', 2)[2].splitlines())
        for word in ('zelium_windows', 'helium-windows', 'SOURCE_TREE', 'ZELIUM_ROOT', 'build.py'):
            self.assertNotIn(word, code)


class SignActionTest(unittest.TestCase):
    """The sign action touches only its input and output, and no tree"""

    def test_no_tree(self):
        text = (SIGN.parent / 'action.yml').read_text()
        for word in ('zelium-tree', 'helium-windows', 'SOURCE_TREE', 'ZELIUM_ROOT', 'build.py',
                     'package.py', 'actions/checkout', 'download-artifact', 'upload-artifact'):
            with self.subTest(word=word):
                self.assertNotIn(word, text)
        self.assertIn("python (Join-Path $env:GITHUB_ACTION_PATH 'sign.py') --what $env:WHAT "
                      '--input $env:INPUT_DIR --output $env:OUTPUT_DIR', text)
        self.assertIn("EVS_PASSWD: ${{ inputs.what == 'binaries' && inputs.evs-passwd || '' }}", text)
        self.assertIn("if: always() && inputs.windows-pfx-base64 != ''", text)
        self.assertEqual(textwrap.dedent(text).count('secrets.'), 0)


if __name__ == '__main__':
    unittest.main()
