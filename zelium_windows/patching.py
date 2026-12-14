# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Applying zelium's patches and files to a source tree that has Helium's.

zelium's patch series is written against Chromium with Helium's patches applied and before
Helium's domain and name substitution (zelium's Linux build never runs those). The Windows build
applies it at the same point: after helium-chromium's and helium-windows' patches, before
substitution. Like zelium's scripts/sync_patches.py, patches apply strictly (--fuzz=0): a hunk
whose context moved is refused rather than placed a few lines off. zelium's chromium/ directory
is then copied in with Helium's mount tool, as scripts/remote.sh does on Linux.
"""

import shutil
import subprocess
from pathlib import Path

from . import ROOT_DIR, WINDOWS_PATCHES


class PatchError(RuntimeError):
    """A patch of a series does not apply"""


def read_series(patches_dir):
    """Returns the patch names of a quilt series, or [] when there is none"""
    series = Path(patches_dir) / 'series'
    if not series.is_file():
        return []
    names = []
    for line in series.read_text(encoding='utf-8').splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            names.append(line)
    return names


def touched_files(patch_path):
    """Returns the tree paths a unified diff reads or writes"""
    files = set()
    for line in Path(patch_path).read_text(encoding='utf-8', errors='replace').splitlines():
        for prefix in ('--- a/', '+++ b/'):
            if line.startswith(prefix):
                files.add(line[len(prefix):].split('\t', 1)[0])
    return files


def find_patch(patch_bin=None):
    """Returns GNU patch: patch_bin when given, else the one on PATH"""
    found = Path(patch_bin) if patch_bin else shutil.which('patch')
    if not found or not Path(found).exists():
        raise FileNotFoundError(f'GNU patch not found: {patch_bin or "patch on PATH"}')
    return Path(found)


def apply_series(tree, patches_dir, patch_bin=None, label=None):
    """Applies a quilt series to tree strictly, in order. Raises PatchError on the first failure."""
    patches_dir = Path(patches_dir)
    names = read_series(patches_dir)
    patch_bin = find_patch(patch_bin)
    label = label or patches_dir
    for number, name in enumerate(names, 1):
        print(f'* Applying {label}: {name} ({number}/{len(names)})', flush=True)
        result = subprocess.run([
            str(patch_bin), '-p1', '--forward', '--fuzz=0', '--no-backup-if-mismatch', '-d',
            str(tree), '-i',
            str(patches_dir / name)
        ],
                                capture_output=True,
                                text=True,
                                check=False)
        if result.returncode != 0:
            print(result.stdout + result.stderr, flush=True)
            raise PatchError(f'{label}: {name} does not apply')
    return names


def mount_overlay(tree, sources_dir):
    """Copies the files of a chromium/ directory into tree with Helium's mount tool"""
    from mount import mount_sources  # helium-chromium/utils, on sys.path from __init__

    conflicts = mount_sources(Path(sources_dir), Path(tree), symlink=False)
    if conflicts:
        for path in conflicts:
            print(f'Differs from {sources_dir}, not copied: {path}', flush=True)
        raise PatchError(f'{tree} already has different files than {sources_dir}')


def apply_zelium(tree, zelium_dir, patch_bin=None):
    """Applies zelium's series and files, then this repository's Windows-only ones"""
    zelium_dir = Path(zelium_dir)
    if not (zelium_dir / 'patches' / 'series').is_file():
        raise FileNotFoundError(f'no zelium checkout at {zelium_dir} (patches/series is missing)')

    applied = apply_series(tree, zelium_dir / 'patches', patch_bin, 'zelium')
    if (zelium_dir / 'chromium').is_dir():
        mount_overlay(tree, zelium_dir / 'chromium')

    applied += apply_series(tree, WINDOWS_PATCHES, patch_bin, 'zelium-windows')
    if (ROOT_DIR / 'chromium').is_dir():
        mount_overlay(tree, ROOT_DIR / 'chromium')
    return applied
