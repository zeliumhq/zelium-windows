# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
#
# Based on helium-windows' scripts/installer.py and signing.py (GPL-3.0, The Helium Authors).
"""Zelium's release packages: an NSIS installer, the mini installer and a portable zip.

No job that runs this code signs anything or has a signing credential (see zeliumhq/zelium's
ci/zelium_ci/chain.py). A build that is not a signed release is packaged straight from the build
outputs (package()). A signed release goes through three jobs of build-steps.yml:

  - prepare_signing() (the package job) stages the build as helium-windows does and sets each
    distinct binary aside, as <its SHA-256>/<its name>, for the sign job;
  - the sign job (.github/actions/sign) signs them, and adds castLabs' VMP signatures of
    chrome.exe and chrome.dll under vmp/;
  - repack() (the repack job) stages the same tree again, puts each signed binary in the place of
    the unsigned one of that digest and name, rebuilds the installer payload from them with full
    compression, and checks every package to hold exactly the signed files; the sign-installers
    job signs the installers last.

fast_archive_compression (a signed release's GN args, see profiles.py) makes the build's own
installer archive with 7-Zip's fastest setting, which only repack() replaces: package() refuses a
build that has it.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import filescfg  # helium-chromium/utils
import helium_version  # helium-chromium/utils

from scripts import SOURCE_TREE, release  # helium-windows
from scripts.installer import VMP_SIGNATURES, get_target_cpu, portable_files  # helium-windows

from zelium_ci import gn_args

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
# The sign job's layout (.github/actions/sign/sign.py): <SHA-256 of the unsigned file>/<its name>,
# and the VMP signatures under vmp/.
_DIGEST = re.compile(r'[0-9a-f]{64}')
VMP_DIR = 'vmp'
# The files of the NSIS installer that the package check compares, as installer/zelium.nsi names
# them.
_NSIS_CHECKED = ('helium.7z', 'setup.exe')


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


def _pe_files(directory):
    return sorted(p for p in directory.rglob('*')
                  if p.is_file() and p.suffix.lower() in ('.exe', '.dll'))


def staged_binaries(work):
    """The binaries of a staging directory that are signed: every .exe and .dll of the portable
    layout and of the installer payload, and setup.exe"""
    return _pe_files(work / 'portable') + _pe_files(work / 'payload') + [work / 'setup.exe']


def fast_archive_compression(build_outputs):
    """Whether the build's GN args made its installer archive with 7-Zip's fastest setting"""
    text = (Path(build_outputs) / 'args.gn').read_text(encoding='utf-8')
    return gn_args.parse(text, 'args.gn').get('fast_archive_compression') == 'true'


def _check_cpu(build_outputs, arch):
    cpu = get_target_cpu(build_outputs)
    if arch and cpu != arch:
        raise ValueError(f'the build is {cpu}, not {arch}')
    return cpu


def prepare_signing(build_outputs, output_dir, arch=None):
    """Sets the binaries to sign aside in output_dir, which must not exist: one copy of each
    distinct file, as <SHA-256>/<name>; returns output_dir

    The installer archive is not used: repack() makes it again from the signed binaries.
    """
    build_outputs = Path(build_outputs).resolve()
    output_dir = Path(output_dir).resolve()
    _check_cpu(build_outputs, arch)
    output_dir.mkdir(parents=True)
    work = release.stage_build(build_outputs, _seven_zip(), arch)
    try:
        for file in staged_binaries(work):
            target = output_dir / release.digest(file) / file.name
            if not target.exists():
                target.parent.mkdir(exist_ok=True)
                shutil.copy2(file, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    count = sum(1 for _ in output_dir.glob('*/*'))
    print(f'{count} distinct binaries to sign in {output_dir}', flush=True)
    return output_dir


def signed_binaries(signed_dir):
    """The sign job's files: ({(unsigned SHA-256, name): signed file}, {name: VMP signature})

    Raises ValueError for anything else in signed_dir.
    """
    signed_dir = Path(signed_dir)
    binaries, signatures = {}, {}
    for path in sorted(signed_dir.rglob('*')):
        relative = path.relative_to(signed_dir)
        if path.is_symlink() or (not path.is_file() and not path.is_dir()):
            raise ValueError(f'{relative} is not a regular file')
        if path.is_dir():
            if len(relative.parts) == 1 and (_DIGEST.fullmatch(relative.name) or
                                             relative.name == VMP_DIR):
                continue
            raise ValueError(f'unexpected directory {relative} in the signed binaries')
        parts = relative.parts
        if len(parts) == 2 and parts[0] == VMP_DIR and Path(parts[1]) in VMP_SIGNATURES:
            signatures[parts[1]] = path
        elif (len(parts) == 2 and _DIGEST.fullmatch(parts[0]) and
              Path(parts[1]).suffix.lower() in ('.exe', '.dll')):
            binaries[(parts[0], parts[1])] = path
        else:
            raise ValueError(f'unexpected file {relative.as_posix()} in the signed binaries')
    if signatures and len(signatures) != len(VMP_SIGNATURES):
        raise ValueError('the signed binaries have some VMP signatures but not all: ' +
                         ', '.join(sorted(signatures)))
    return binaries, signatures


def _put_signed(work, signed_dir):
    """Replaces every binary of the staging directory with the signed file of its digest and name,
    and adds the VMP signatures beside chrome.exe and chrome.dll; every signed file must be used"""
    binaries, signatures = signed_binaries(signed_dir)
    used = set()
    for file in staged_binaries(work):
        key = (release.digest(file), file.name)
        signed = binaries.get(key)
        if signed is None:
            raise ValueError(f'{file.relative_to(work).as_posix()} (SHA-256 {key[0][:16]}...) '
                             'is not one of the binaries the package job set aside')
        shutil.copy2(signed, file)
        used.add(key)
    unused = sorted(f'{digest}/{name}' for digest, name in set(binaries) - used)
    if unused:
        raise ValueError('signed binaries this build does not have: ' + ', '.join(unused))
    if signatures:
        payload_dll, = (work / 'payload/Helium-bin').glob('*/chrome.dll')
        for name, path in signatures.items():
            shutil.copy2(path, work / 'portable' / name)
            shutil.copy2(path, payload_dll.parent / name)
    print(f'{len(used)} signed binaries in place'
          f'{", with VMP signatures" if signatures else ""}', flush=True)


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
    # The mini installer's decoder needs Chromium's own BCJ2/LZMA settings. fast=False: the full
    # compression, whatever fast_archive_compression the build had.
    archive.GetLZMAExec = lambda _: str(seven_zip)
    archive.CompressUsingLZMA(str(build_outputs), str(work / 'helium.packed.7z'),
                              str(work / 'helium.7z'), True, False, strip_time=True)
    release.rebuild_mini_installer(work)
    return create_packages(work / 'portable', outputs, installer_inputs=work), outputs


def verify_nsis_installer(nsis, temp, seven_zip, expected):
    """helium-windows' release.verify_nsis_installer, extracting only the two files it compares

    installer/zelium.nsi stores setup.exe and the installer archive (SetCompress off) but
    compresses the side panels of its welcome and finish pages (SetCompress auto), and 7-Zip
    cannot extract such a mixed-mode NSIS installer whole: `7z x` of it ends with "ERROR: Not
    implemented" and exit status 2. Like tools/compare_builds.py, this extracts setup.exe and
    helium.7z alone; upstream's check compares no other file. Each must be there exactly once and
    be the signed input.
    """
    directory = temp / 'nsis'
    directory.mkdir()
    # -aou: a second entry of the same path is extracted under another name, not over the first.
    subprocess.run([
        str(seven_zip), 'x', str(nsis), f'-o{directory}', '-y', '-aou',
        *(f'-ir!{name}' for name in _NSIS_CHECKED)
    ],
                   check=True)
    extracted = {
        path.relative_to(directory).as_posix(): path
        for path in sorted(directory.rglob('*')) if not path.is_dir()
    }
    if sorted(Path(relative).name for relative in extracted) != sorted(_NSIS_CHECKED):
        raise ValueError('want one setup.exe and one helium.7z from the NSIS installer, got: ' +
                         (', '.join(extracted) or 'nothing'))
    found = {path.name: path for path in extracted.values()}
    for name, value in (('setup.exe', expected['setup']), ('helium.7z', expected['archive'])):
        release.check_equal(release.digest(found[name]), value, f'NSIS {name}')


def verify_packages(work, seven_zip, installer, mini_installer, portable, expected):
    """helium-windows' release.verify_packages, with verify_nsis_installer in place of upstream's
    check of the NSIS installer: each package must hold exactly the signed files of work

    A check that helium-windows adds to its verify_packages has to be added here too
    (tests/test_packaging.py compares the two).
    """
    expected = {**expected, 'archive': release.digest(work / 'helium.packed.7z')}
    with tempfile.TemporaryDirectory(prefix='verify-', dir=work) as temp:
        temp = Path(temp)
        release.verify_mini_installer(mini_installer, temp, seven_zip, expected)
        verify_nsis_installer(installer, temp, seven_zip, expected)
        release.verify_portable_zip(portable, expected)
    print('Verified both installers and the portable zip against the signed files', flush=True)


def write_checksums(files, directory, cpu):
    """SHA256SUMS-<cpu>.txt, named by CPU so that two architectures' sums can sit together"""
    lines = []
    for file in sorted(files):
        with open(file, 'rb') as stream:
            lines.append(f'{hashlib.file_digest(stream, "sha256").hexdigest()}  {file.name}\n')
    (directory / f'SHA256SUMS-{cpu}.txt').write_text(''.join(lines), encoding='utf-8')


def package(build_outputs, output_dir, arch=None):
    """Makes the unsigned release packages in output_dir, with their checksums; returns it"""
    build_outputs = Path(build_outputs).resolve()
    output_dir = Path(output_dir).resolve()
    cpu = _check_cpu(build_outputs, arch)
    if fast_archive_compression(build_outputs):
        raise ValueError('the build made its installer archive with fast_archive_compression, '
                         'which only a signed release compresses again (repack); not packaging '
                         'it unsigned')
    packages = create_packages(build_outputs, output_dir)
    write_checksums(packages, output_dir, cpu)
    return output_dir


def repack(build_outputs, signed_dir, output_dir, arch=None):
    """Makes the packages of the signed binaries in output_dir, which must not exist: the three
    packages and nothing else, the installers not signed yet; returns output_dir"""
    build_outputs = Path(build_outputs).resolve()
    output_dir = Path(output_dir).resolve()
    _check_cpu(build_outputs, arch)
    seven_zip = _seven_zip()
    work = release.stage_build(build_outputs, seven_zip, arch)
    try:
        _put_signed(work, signed_dir)
        # The signed inputs, so that every package can be checked to hold exactly them.
        expected = {
            'payload': release.inventory(work / 'payload'),
            'portable': release.inventory(work / 'portable'),
            'setup': release.digest(work / 'setup.exe'),
        }
        (installer, mini_installer, portable), _ = _build_staged_packages(
            work, build_outputs, seven_zip)
        verify_packages(work, seven_zip, installer, mini_installer, portable, expected)
        output_dir.mkdir(parents=True)
        for file in (installer, mini_installer, portable):
            shutil.copy2(file, output_dir / file.name)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return output_dir
