#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Smoke test of a build's packages on a GitHub-hosted Windows runner (smoke.yml).

    python tools/smoke_packages.py DIR --arch x64 --helium-version 0.23.3.1 \
        --chromium-version 159.0.8154.58 [--legacy]

DIR holds the build's zelium_<version>-<commit>_<cpu>-windows.zip and -installer.exe. Each is
checked for what zelium ships in it and started with the smoke test of zelium's CI package
(ci/smoke.py of ZELIUM_CI's parent: headless, with the sandbox, DevTools, chrome://version, a local
page, 30 s alive, a clean exit):

1. the portable zip, unpacked: its files, and chrome.exe's version resource (the product's name
   and Helium's version);
2. the installer, run silently (/S) for this user as a user would run it: the browser it installs
   under %LOCALAPPDATA% and its entry among the installed programs.

Runs both and fails at the end if either failed; writes a table to GITHUB_STEP_SUMMARY. The mini
installer is setup.exe with the same archive, which the installer runs too. The installer and the
browser run without the job's tokens and the runner's file commands (zelium_ci.gha.untrusted_env).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import winreg
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
# zelium's CI package: the one the zelium-ci action loaded, else the submodule's.
CI_DIR = Path(os.environ.get('ZELIUM_CI') or ROOT_DIR / 'zelium' / 'ci').resolve()
SMOKE = CI_DIR / 'smoke.py'
sys.path.insert(0, str(CI_DIR))

from zelium_ci import gha  # noqa: E402  pylint: disable=wrong-import-position

# What the browser loads at its start, in the zip's folder and in an installation's version folder.
PORTABLE_FILES = ('chrome.exe', 'chrome.dll', 'chrome_elf.dll', 'resources.pak',
                  'chrome_100_percent.pak', 'chrome_200_percent.pak', 'icudtl.dat',
                  'v8_context_snapshot.bin', 'locales/en-US.pak')
INSTALLED_FILES = ('chrome.dll', 'chrome_elf.dll', 'resources.pak', 'icudtl.dat',
                   'v8_context_snapshot.bin', 'locales/en-US.pak')
UNINSTALL_KEY = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'


class Checks:
    """Collects failures, so one run reports all of them"""

    def __init__(self):
        self.failed = []
        self.results = {}

    def fail(self, message):
        print(f'::error::{message}', flush=True)
        self.failed.append(message)


def one(directory, pattern, checks):
    matches = sorted(path for path in directory.glob(pattern)
                     if not path.name.endswith('-mini-installer.exe'))
    if len(matches) != 1:
        checks.fail(f'want one {pattern} in {directory}, found {[m.name for m in matches]}')
        return None
    return matches[0]


def version_info(exe):
    """chrome.exe's version resource, as Windows reads it"""
    script = ('$v = (Get-Item -LiteralPath $env:SMOKE_EXE).VersionInfo; '
              '@{ProductName=$v.ProductName; FileVersion=$v.FileVersion; '
              'CompanyName=$v.CompanyName; FileDescription=$v.FileDescription} | ConvertTo-Json')
    out = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True,
                         text=True, check=True, env={**os.environ, 'SMOKE_EXE': str(exe)})
    return json.loads(out.stdout)


def smoke(name, exe, args, checks):
    print(f'::group::{name}: smoke.py', flush=True)
    start = time.monotonic()
    status = subprocess.run([sys.executable, str(SMOKE), '--browser', str(exe),
                             '--helium-version', args.helium_version,
                             '--chromium-version', args.chromium_version,
                             '--work-dir', str(args.work)], check=False).returncode
    print('::endgroup::', flush=True)
    seconds = time.monotonic() - start
    if status == 0:
        checks.results[name] = f'passed in {seconds:.0f} s'
    else:
        checks.results[name] = f'failed in {seconds:.0f} s'
        checks.fail(f'{name}: the smoke test failed')
    print(f'{name}: {checks.results[name]}', flush=True)


def check_files(base, files, what, checks):
    for file in files:
        if not (base / file).is_file():
            checks.fail(f'{what}: no {file}')


def portable(args, checks):
    archive = one(args.dir, f'zelium_{args.helium_version}-*_{args.arch}-windows.zip', checks)
    if not archive:
        checks.results['portable zip'] = 'failed (missing)'
        return
    target = args.work / 'portable'
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(target)
    top = target / archive.stem
    if not top.is_dir():
        checks.fail(f'portable zip: no folder {archive.stem} in it')
        checks.results['portable zip'] = 'failed (layout)'
        return
    check_files(top, PORTABLE_FILES + (f'{args.helium_version}.manifest',), 'portable zip',
                checks)
    info = version_info(top / 'chrome.exe')
    print(f'chrome.exe: {info}', flush=True)
    if info.get('ProductName') != args.product_name:
        checks.fail(f'chrome.exe names {info.get("ProductName")!r}, not {args.product_name!r}')
    if info.get('FileVersion') != args.helium_version:
        checks.fail(f'chrome.exe is version {info.get("FileVersion")!r}, not Helium\'s '
                    f'{args.helium_version}')
    smoke('portable zip', top / 'chrome.exe', args, checks)


def installations(local):
    """The browsers installed for this user, in <product> or <company>/<product> of local

    Resolved, since %LOCALAPPDATA% holds a junction to itself ("Application Data") through which
    every installation shows up a second time."""
    return {path.resolve() for pattern in ('*/Application/chrome.exe', '*/*/Application/chrome.exe')
            for path in local.glob(pattern)}


def installed_entries():
    """(subkey, values) of every program installed for this user"""
    entries = []
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            name = winreg.EnumKey(root, index)
            values = {}
            with winreg.OpenKey(root, name) as key:
                for value in range(winreg.QueryInfoKey(key)[1]):
                    item, data, _ = winreg.EnumValue(key, value)
                    values[item] = data
            entries.append((name, values))
    return entries


def installer(args, checks):
    setup = one(args.dir, f'zelium_{args.helium_version}-*_{args.arch}-installer.exe', checks)
    if not setup:
        checks.results['installer'] = 'failed (missing)'
        return
    local = Path(os.environ['LOCALAPPDATA'])
    before = installations(local)
    print(f'::group::installer: {setup.name} /S', flush=True)
    start = time.monotonic()
    try:
        status = subprocess.run([str(setup), '/S'], timeout=900, check=False,
                                env=gha.untrusted_env()).returncode
    except subprocess.TimeoutExpired:
        status = 'a timeout after 900 s'
    print('::endgroup::', flush=True)
    print(f'installer: exit {status} after {time.monotonic() - start:.0f} s', flush=True)
    if status != 0:
        checks.fail(f'installer: /S ended with {status}')
        checks.results['installer'] = 'failed (install)'
        return
    found = sorted(installations(local) - before)
    if len(found) != 1:
        checks.fail(f'installer: want one new Application\\chrome.exe under {local}, found '
                    f'{[str(path) for path in found]}')
        checks.results['installer'] = 'failed (install)'
        return
    exe = found[0]
    print(f'installed: {exe}', flush=True)
    check_files(exe.parent / args.helium_version, INSTALLED_FILES, 'installation', checks)
    folder = str(exe.parent).lower()
    entries = [(name, values) for name, values in installed_entries()
               if any(folder in str(values.get(key, '')).lower()
                      for key in ('InstallLocation', 'DisplayIcon', 'UninstallString'))]
    for name, values in entries:
        print(f'installed program {name}: ' + json.dumps(
            {key: values.get(key) for key in ('DisplayName', 'DisplayVersion', 'Publisher')}),
              flush=True)
    if len(entries) != 1:
        checks.fail(f'installation: want one entry among the installed programs for '
                    f'{exe.parent}, found {len(entries)}')
    elif args.entry_name not in str(entries[0][1].get('DisplayName', '')):
        checks.fail(f'installation: its entry is named {entries[0][1].get("DisplayName")!r}')
    smoke('installer', exe, args, checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('dir', type=Path)
    parser.add_argument('--arch', required=True, choices=('x64', 'arm64'))
    parser.add_argument('--helium-version', required=True)
    parser.add_argument('--chromium-version', required=True)
    parser.add_argument('--legacy', action='store_true',
                        help='a build of a zelium from before 59cbd47 (2026-12-18), whose '
                             'chrome.exe says Helium and whose installed program Chromium')
    args = parser.parse_args()
    args.product_name = 'Helium' if args.legacy else 'Zelium'
    args.entry_name = 'Chromium' if args.legacy else 'Zelium'
    args.dir = args.dir.resolve()
    args.work = Path(tempfile.mkdtemp(prefix='zelium-smoke-'))

    checks = Checks()
    try:
        portable(args, checks)
        installer(args, checks)
    finally:
        shutil.rmtree(args.work, ignore_errors=True)

    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as file:
            file.write(f'### Smoke test of Zelium {args.helium_version} ({args.arch})\n\n'
                       '| Package | Result |\n|---|---|\n')
            for name in ('portable zip', 'installer'):
                file.write(f'| {name} | {checks.results.get(name, "not run")} |\n')
    if checks.failed:
        print(f'::error::the smoke test failed: {len(checks.failed)} problem(s)', flush=True)
        return 1
    print('all packages passed', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
