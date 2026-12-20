#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Compare two extracted Windows CI artifacts, including both installers' payloads.

Run on the downloaded artifacts of two trusted CI runs. Requires 7-Zip with PE and NSIS support.
No installer is run. Any change, including a change to packaging alone, fails the comparison.
"""

import argparse
import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular file: {path}')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def tree(root):
    entries = {p.relative_to(root).as_posix(): digest(p) for p in root.rglob('*') if not p.is_dir()}
    if not entries:
        raise ValueError(f'No files in {root}')
    return entries


def inspect(directory, seven_zip):
    def extract(src, dest, *args):
        subprocess.run([seven_zip, 'x', '-y', '-aou', '-o' + str(dest), *args, str(src)],
                       stdout=subprocess.DEVNULL, check=True)

    portable, = directory.glob('zelium_*-windows.zip')
    stem = portable.name.removesuffix('-windows.zip')
    installer = directory / (stem + '-installer.exe')
    mini = directory / (stem + '-mini-installer.exe')
    packages = {p.name: digest(p) for p in (portable, installer, mini)}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        extract(portable, root / 'zip')
        # 7-Zip cannot extract every compressed wizard bitmap in a mixed-mode NSIS
        # archive. The full installer digest above still covers all its resources.
        extract(installer, root / 'nsis', '-ir!helium.7z', '-ir!setup.exe')
        extract(mini, root / 'mini', '-tPE')
        payload, = (root / 'nsis').rglob('helium.7z')
        setup, = (root / 'nsis').rglob('setup.exe')
        resources = root / 'mini/.rsrc'
        if digest(payload) != digest(resources / 'B7/HELIUM.PACKED.7Z'):
            raise ValueError(f'{stem}: installers embed different payloads')
        extract(resources / 'BL/SETUP.EX_', root / 'setup')
        if digest(setup) != digest(root / 'setup/setup.exe'):
            raise ValueError(f'{stem}: installers embed different setup programs')
        extract(payload, root / 'inner')
        extract(root / 'inner/helium.7z', root / 'installed')
        result = {'packages': packages, 'portable': tree(root / 'zip'),
                  'installed': tree(root / 'installed'), 'setup': {'setup.exe': digest(setup)}}
        def browser_hash(files):
            dll, = [value for name, value in files.items() if name.endswith('/chrome.dll')]
            return dll

        if browser_hash(result['portable']) != browser_hash(result['installed']):
            raise ValueError(f'{stem}: installed and portable chrome.dll differ')
        return result


def compare(first, second):
    different = False
    for kind, left in first.items():
        right = second[kind]
        names = left.keys() | right.keys()
        changed = sorted(name for name in names if left.get(name) != right.get(name))
        print(f'{kind}: {len(names) - len(changed)}/{len(names)} identical')
        for name in changed:
            print(f'  {name}: {left.get(name, "missing")} -> {right.get(name, "missing")}')
            different = True
    return int(different)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cached', type=Path)
    parser.add_argument('repro', type=Path)
    args = parser.parse_args()
    tool = shutil.which('7zz') or shutil.which('7z')
    if not tool:
        parser.error('7zz or 7z is required')
    if args.cached.samefile(args.repro):
        parser.error('provide two distinct artifact directories')
    return compare(inspect(args.cached, tool), inspect(args.repro, tool))


if __name__ == '__main__':
    raise SystemExit(main())
