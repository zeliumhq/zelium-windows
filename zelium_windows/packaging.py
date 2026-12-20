# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
#
# Based on helium-windows' scripts/installer.py and signing.py (GPL-3.0, The Helium Authors).
"""Zelium's release packages: an NSIS installer, the mini installer and a portable zip.

Without signing credentials the packages are made straight from the build outputs. With them,
helium-windows' staging is used: the binaries are copied out, signed once per distinct file,
the installer payload is rebuilt from the signed copies, every package is checked to hold exactly
the signed files, and the installers are signed last.

Signing is chosen by what the environment has:
  - Azure Artifact Signing: AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET,
    AZURE_SIGNING_ENDPOINT, AZURE_SIGNING_ACCOUNT, AZURE_SIGNING_CERTIFICATE_NAME and
    AZURE_SIGNING_DLIB (path to Azure.CodeSigning.Dlib.dll), as helium-windows signs.
  - A PFX certificate: WINDOWS_PFX_PATH and WINDOWS_PFX_PASSWORD.
  - Neither: unsigned packages. Some but not all of the Azure values is an error.
EVS_PASSWD (with EVS_ACCOUNT_NAME) adds castlabs' VMP signature for Widevine, as Helium does.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import filescfg  # helium-chromium/utils
import helium_version  # helium-chromium/utils

from scripts import SOURCE_TREE, release  # helium-windows
from scripts.installer import VMP_SIGNATURES, get_target_cpu, portable_files  # helium-windows

from zelium_ci import retry

from . import HELIUM_REPO, HELIUM_WINDOWS, ROOT_DIR

PRODUCT = 'Zelium'
PROJECT_URL = 'https://github.com/zeliumhq/zelium'
_NSIS_SCRIPT = ROOT_DIR / 'installer' / 'zelium.nsi'
_ICON = SOURCE_TREE / 'chrome' / 'app' / 'theme' / 'chromium' / 'win' / 'chromium.ico'
# The side panel of the installer's welcome and finish pages, zelium_wizard_<scale>.bmp for the
# scales installer/zelium.nsi picks from, which zelium's apply_branding.py puts beside the icon; a
# zelium from before them has none, and the pages keep NSIS's picture.
_WIZARD_DIR = _ICON.parent
_WIZARD_SCALES = (100, 125, 150, 175, 200, 225, 250, 300)
_INSTALL_MODES = SOURCE_TREE / 'chrome' / 'install_static' / 'chromium_install_modes.h'
_AZURE_ENV = ('AZURE_TENANT_ID', 'AZURE_CLIENT_ID', 'AZURE_CLIENT_SECRET', 'AZURE_SIGNING_ENDPOINT',
              'AZURE_SIGNING_ACCOUNT', 'AZURE_SIGNING_CERTIFICATE_NAME')


def helium_version_string():
    parts = helium_version.get_version_parts(HELIUM_REPO, HELIUM_WINDOWS)
    return '.'.join(
        parts[name] for name in ('HELIUM_MAJOR', 'HELIUM_MINOR', 'HELIUM_PATCH', 'HELIUM_PLATFORM'))


def zelium_revision():
    """The built zelium commit, as build.py recorded it in the tree"""
    stamp = SOURCE_TREE / '.zelium-revision'
    revision = os.environ.get('ZELIUM_REVISION') or (
        stamp.read_text(encoding='utf-8').strip() if stamp.is_file() else 'unknown')
    return revision[:8]


def install_subdir():
    """The install directory under %LOCALAPPDATA% / Program Files, as setup.exe makes it"""
    text = _INSTALL_MODES.read_text(encoding='utf-8')
    names = []
    for constant in ('kCompanyPathName', 'kProductPathName'):
        match = re.search(rf'{constant}\[\]\s*=\s*L"([^"]*)"', text)
        if not match:
            raise ValueError(f'{constant} not found in {_INSTALL_MODES}')
        names.append(match[1])
    return '\\'.join(name for name in names if name)


def _run_online(command, what):
    """Runs a command that uses a service on the network, again when it fails"""
    retry.call(lambda: subprocess.run(command, check=True), what,
               errors=(subprocess.CalledProcessError,))


def _seven_zip():
    return Path(shutil.which('7z') or 'C:/Program Files/7-Zip/7z.exe')


def _build_nsis(version, display_version, arch, inputs, output):
    wizard = []
    if all((_WIZARD_DIR / f'zelium_wizard_{scale}.bmp').is_file() for scale in _WIZARD_SCALES):
        wizard = [f'-DWIZARD_DIR={_WIZARD_DIR}']
    subprocess.run([
        str(SOURCE_TREE / 'third_party' / 'nsis' / 'makensis.exe'),
        '-NOCD',
        f'-DVERSION={version}',
        f'-DDISPLAY_VERSION={display_version}',
        f'-DARCH={arch}',
        f'-DINSTALL_SUBDIR={install_subdir()}',
        f'-DSETUP_EXE={inputs / "setup.exe"}',
        f'-DARCHIVE_7Z={inputs / "helium.packed.7z"}',
        f'-DICON_FILE={_ICON}',
        f'-DOUTPUT_FILE={output}',
        f'-DLICENSE_FILE={ROOT_DIR / "LICENSE"}',
        *wizard,
        str(_NSIS_SCRIPT),
    ],
                   check=True)


def create_packages(build_outputs, output_dir, *, installer_inputs=None):
    """Makes the three packages; installer_inputs holds setup.exe and the installer archive"""
    build_outputs = Path(build_outputs).resolve()
    installer_inputs = Path(installer_inputs or build_outputs).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    version = helium_version_string()
    revision = zelium_revision()
    cpu = get_target_cpu(installer_inputs)
    stem = f'zelium_{version}-{revision}_{cpu}'

    installer = output_dir / f'{stem}-installer.exe'
    _build_nsis(version, f'{version} ({revision})', cpu, installer_inputs, installer)

    mini_installer = output_dir / f'{stem}-mini-installer.exe'
    shutil.copy2(installer_inputs / 'mini_installer.exe', mini_installer)

    timestamp = None
    committime = SOURCE_TREE / 'build' / 'util' / 'LASTCHANGE.committime'
    if committime.is_file():
        timestamp = int(committime.read_text())
    portable = output_dir / f'{stem}-windows.zip'
    filescfg.create_archive(portable_files(build_outputs), tuple(), build_outputs, portable,
                            timestamp)
    return installer, mini_installer, portable


class Signer:
    """Authenticode signing with signtool, through Azure Artifact Signing or a PFX file"""

    def __init__(self, mode, signtool):
        self.mode = mode
        self.signtool = signtool
        self.timestamp = os.environ.get('WINDOWS_TIMESTAMP_URL') or (
            'http://timestamp.acs.microsoft.com' if mode == 'azure' else
            'http://timestamp.digicert.com')
        self.metadata = None

    @classmethod
    def from_env(cls):
        """A signer for the credentials in the environment, or None for unsigned packages"""
        azure = [name for name in _AZURE_ENV if os.environ.get(name)]
        if azure and len(azure) != len(_AZURE_ENV):
            missing = sorted(set(_AZURE_ENV) - set(azure))
            raise ValueError('Azure Artifact Signing is half configured, missing: ' +
                             ', '.join(missing))
        if azure:
            dlib = os.environ.get('AZURE_SIGNING_DLIB')
            if not dlib or not Path(dlib).is_file():
                raise ValueError(f'AZURE_SIGNING_DLIB is not a file: {dlib!r}')
            return cls('azure', find_signtool())
        if os.environ.get('WINDOWS_PFX_PATH'):
            if not Path(os.environ['WINDOWS_PFX_PATH']).is_file():
                raise ValueError('WINDOWS_PFX_PATH is not a file')
            return cls('pfx', find_signtool())
        return None

    def _credentials(self, work):
        if self.mode == 'pfx':
            return ['/f', os.environ['WINDOWS_PFX_PATH'], '/p',
                    os.environ.get('WINDOWS_PFX_PASSWORD', '')]
        if not self.metadata:
            self.metadata = work / 'metadata.json'
            self.metadata.write_text(json.dumps({
                'Endpoint': os.environ['AZURE_SIGNING_ENDPOINT'],
                'CodeSigningAccountName': os.environ['AZURE_SIGNING_ACCOUNT'],
                'CertificateProfileName': os.environ['AZURE_SIGNING_CERTIFICATE_NAME'],
                # Only EnvironmentCredential, never a runner's cached login.
                'ExcludeCredentials': [
                    'ManagedIdentityCredential', 'WorkloadIdentityCredential',
                    'SharedTokenCacheCredential', 'VisualStudioCredential',
                    'VisualStudioCodeCredential', 'AzureCliCredential',
                    'AzurePowerShellCredential', 'AzureDeveloperCliCredential',
                    'InteractiveBrowserCredential'
                ],
            }), encoding='utf-8')
        return ['/dlib', os.environ['AZURE_SIGNING_DLIB'], '/dmdf', str(self.metadata)]

    def sign(self, files, description, work):
        files = [str(f) for f in files]
        for start in range(0, len(files), 32):
            # The timestamp server and Azure's signing service fail now and then. Signing a file
            # again replaces its signature.
            _run_online([
                str(self.signtool), 'sign', '/fd', 'SHA256', '/tr', self.timestamp, '/td',
                'SHA256', *self._credentials(work), '/d', description, '/du', PROJECT_URL,
                *files[start:start + 32]
            ], 'signtool sign')
        if os.environ.get('WINDOWS_SIGN_VERIFY', '1') != '0':
            # /pa: Authenticode policy; /tw warns on a missing timestamp, and check=True fails
            # on warnings (2) as on errors (1).
            for start in range(0, len(files), 32):
                subprocess.run(
                    [str(self.signtool), 'verify', '/pa', '/all', '/tw', *files[start:start + 32]],
                    check=True)


def find_signtool():
    program_files = os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')
    kits = Path(program_files) / 'Windows Kits/10/bin'
    tools = list(kits.glob('*/x64/signtool.exe'))
    if tools:
        return max(tools, key=lambda p: tuple(int(n) for n in p.parents[1].name.split('.')))
    found = shutil.which('signtool')
    if found:
        return Path(found)
    raise FileNotFoundError('signtool.exe not found; install the Windows SDK')


def _pe_files(directory):
    return sorted(p for p in directory.rglob('*')
                  if p.is_file() and p.suffix.lower() in ('.exe', '.dll'))


def _sign_staged(work, signer):
    """Signs each distinct binary once and copies the result to every layout that has it"""
    groups = {}
    for file in _pe_files(work / 'portable') + _pe_files(work / 'payload') + [work / 'setup.exe']:
        description = (f'{PRODUCT} Update Helper'
                       if file.name.lower() == 'helium_update_helper.exe' else PRODUCT)
        groups.setdefault((description, release.digest(file)), []).append(file)

    for description in sorted({label for label, _ in groups}):
        originals = [paths[0] for (label, _), paths in groups.items() if label == description]
        signer.sign(originals, description, work)
    for original, *copies in groups.values():
        for destination in copies:
            shutil.copy2(original, destination)


def _vmp_sign_staged(work):
    """Adds castlabs' VMP signature to chrome.exe and chrome.dll, after Authenticode"""
    portable = work / 'portable'
    payload_dll, = (work / 'payload/Helium-bin').glob('*/chrome.dll')
    evs = (sys.executable, '-m', 'castlabs_evs.vmp', '-n', 'sign')
    # castlabs' service; a second run keeps a signature the first one wrote.
    _run_online([*evs, '--intermediate', str(portable / 'chrome.dll')], 'VMP signing')
    _run_online([*evs, str(portable / 'chrome.exe'), str(portable / 'chrome.exe.sig')],
                'VMP signing')
    for name in VMP_SIGNATURES:
        shutil.copy2(portable / name, payload_dll.parent / name)


def _build_staged_packages(work, build_outputs, seven_zip):
    """helium-windows' release.build_packages, making Zelium's packages"""
    outputs = work / 'artifacts'
    subprocess.run([
        str(seven_zip), 'a', '-t7z',
        str(work / 'helium.7z'),
        str(work / 'payload/Helium-bin'), '-mx0'
    ],
                   check=True)
    archive = release.load_chromium_tool('create_installer_archive')
    # The mini installer's decoder needs Chromium's own BCJ2/LZMA settings.
    archive.GetLZMAExec = lambda _: str(seven_zip)
    archive.CompressUsingLZMA(str(build_outputs), str(work / 'helium.packed.7z'),
                              str(work / 'helium.7z'), True, False, strip_time=True)
    release.rebuild_mini_installer(work)
    return create_packages(work / 'portable', outputs, installer_inputs=work), outputs


def write_checksums(files, directory, cpu):
    """SHA256SUMS-<cpu>.txt, named by CPU so that two architectures' sums can sit together"""
    lines = []
    for file in sorted(files):
        with open(file, 'rb') as stream:
            lines.append(f'{hashlib.file_digest(stream, "sha256").hexdigest()}  {file.name}\n')
    (directory / f'SHA256SUMS-{cpu}.txt').write_text(''.join(lines), encoding='utf-8')


def package(build_outputs, output_dir, arch=None):
    """Makes the release packages in output_dir (signed when credentials are set); returns it"""
    build_outputs = Path(build_outputs).resolve()
    output_dir = Path(output_dir).resolve()
    cpu = get_target_cpu(build_outputs)
    if arch and cpu != arch:
        raise ValueError(f'the build is {cpu}, not {arch}')

    signer = Signer.from_env()
    vmp = bool(os.environ.get('EVS_PASSWD'))
    if not signer and not vmp:
        print('No signing credentials: making unsigned packages', flush=True)
        packages = create_packages(build_outputs, output_dir)
        write_checksums(packages, output_dir, cpu)
        return output_dir

    seven_zip = _seven_zip()
    work = release.stage_build(build_outputs, seven_zip, arch)
    if signer:
        print(f'Signing with {signer.mode}', flush=True)
        _sign_staged(work, signer)
    if vmp:
        _vmp_sign_staged(work)

    # The signed inputs, so that every package can be checked to hold exactly them.
    expected = {
        'payload': release.inventory(work / 'payload'),
        'portable': release.inventory(work / 'portable'),
        'setup': release.digest(work / 'setup.exe'),
    }
    (installer, mini_installer, portable), staged = _build_staged_packages(
        work, build_outputs, seven_zip)
    release.verify_packages(work, seven_zip, installer, mini_installer, portable, expected)
    if signer:
        signer.sign([installer, mini_installer], f'{PRODUCT} Installer', work)

    output_dir.mkdir(parents=True, exist_ok=True)
    packages = []
    for file in (installer, mini_installer, portable):
        packages.append(Path(shutil.copy2(file, output_dir / file.name)))
    write_checksums(packages, output_dir, cpu)
    shutil.rmtree(staged.parent, ignore_errors=True)
    return output_dir

