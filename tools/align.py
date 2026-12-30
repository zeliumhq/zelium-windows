#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Keeps helium-windows on the same Helium as zelium.

zelium pins helium-linux, which pins helium-chromium (Helium itself, with Chromium's version).
zelium's patches are written against that helium-chromium, so the Windows build must use the
helium-windows commit that pins the same one. helium-windows' main branch often runs a few
commits ahead of helium-linux's; it is never right to just take its latest commit.

    align.py check   exit 1 unless helium-windows pins zelium's helium-chromium
    align.py find    print the newest helium-windows commit that pins it
    align.py bump    check that commit out in the helium-windows submodule and stage it

find and bump exit with 3 when no helium-windows commit pins it yet.

zelium is read from ZELIUM_DIR (default: ./zelium), helium-linux from its submodule when it is
checked out there, else fetched (public, a few hundred KiB).
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import HELIUM_WINDOWS, ZELIUM_DIR
from zelium_ci import retry

HELIUM_LINUX_URL = 'https://github.com/imputnet/helium-linux'
# find and bump exit with this when helium-windows has no commit on zelium's Helium yet.
NOT_YET = 3
HELIUM_WINDOWS_URL = 'https://github.com/imputnet/helium-windows'


def git(*args, cwd=None, check=True):
    result = subprocess.run(['git', *map(str, args)], cwd=cwd, capture_output=True, text=True,
                            check=False)
    if check and result.returncode:
        raise RuntimeError(f'git {" ".join(map(str, args))}: {result.stderr.strip()}')
    return result.stdout.strip() if result.returncode == 0 else None


def fetch(repo, url, ref, *options):
    """git fetch of ref from url, again when it fails (GitHub does, now and then)"""
    retry.call(lambda: git('-C', repo, 'fetch', '-q', *options, url, ref), f'Fetching {url}',
               errors=(RuntimeError,))


def gitlink(repo, commit, path):
    """The commit a tree records for a submodule path, or None if the commit is not there"""
    line = git('-C', repo, 'ls-tree', commit, path, check=False)
    if not line:
        return None
    mode, kind, sha = line.split(None, 3)[:3]
    if mode != '160000' or kind != 'commit':
        raise RuntimeError(f'{path} in {repo}@{commit} is not a submodule')
    return sha


def zelium_helium_chromium(zelium_dir):
    """(helium-linux commit, helium-chromium commit) that zelium's HEAD pins"""
    helium_linux = gitlink(zelium_dir, 'HEAD', 'helium-linux')
    if not helium_linux:
        raise RuntimeError(f'{zelium_dir} pins no helium-linux')
    local = zelium_dir / 'helium-linux'
    if (local / '.git').exists():
        found = gitlink(local, helium_linux, 'helium-chromium')
        if found:
            return helium_linux, found
    with tempfile.TemporaryDirectory() as temp:
        git('init', '-q', '--bare', temp)
        fetch(temp, HELIUM_LINUX_URL, helium_linux, '--depth=1', '--filter=blob:none')
        return helium_linux, gitlink(temp, 'FETCH_HEAD', 'helium-chromium')


def windows_helium_chromium():
    """(helium-windows commit, helium-chromium commit) that this repository pins"""
    helium_windows = gitlink(ROOT_DIR, 'HEAD', 'helium-windows')
    if not helium_windows:
        # Not committed yet: what is staged or checked out.
        helium_windows = git('-C', HELIUM_WINDOWS, 'rev-parse', 'HEAD')
    found = gitlink(HELIUM_WINDOWS, helium_windows, 'helium-chromium')
    if not found:
        fetch(HELIUM_WINDOWS, HELIUM_WINDOWS_URL, helium_windows)
        found = gitlink(HELIUM_WINDOWS, helium_windows, 'helium-chromium')
    return helium_windows, found


def find_windows_commit(helium_chromium):
    """The newest commit on helium-windows' main that pins helium_chromium, or None"""
    if git('-C', HELIUM_WINDOWS, 'rev-parse', '--is-shallow-repository') == 'true':
        fetch(HELIUM_WINDOWS, HELIUM_WINDOWS_URL, 'main', '--unshallow')
    fetch(HELIUM_WINDOWS, HELIUM_WINDOWS_URL, 'main')
    main = git('-C', HELIUM_WINDOWS, 'rev-parse', 'FETCH_HEAD')
    for commit in git('-C', HELIUM_WINDOWS, 'rev-list', '--first-parent', main).splitlines():
        pinned = gitlink(HELIUM_WINDOWS, commit, 'helium-chromium')
        if pinned == helium_chromium:
            return commit
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('check', 'find', 'bump'))
    parser.add_argument('--zelium', type=Path, default=ZELIUM_DIR)
    args = parser.parse_args()

    helium_linux, wanted = zelium_helium_chromium(args.zelium.resolve())
    helium_windows, pinned = windows_helium_chromium()
    print(f'zelium:          helium-linux {helium_linux[:12]} -> helium-chromium {wanted[:12]}')
    print(f'zelium-windows:  helium-windows {helium_windows[:12]} -> helium-chromium {pinned[:12]}')

    if args.command == 'check':
        if pinned != wanted:
            sys.exit('helium-windows is on another Helium than zelium; run '
                     '`tools/align.py bump` (or the bump workflow) and commit the submodule')
        print('aligned')
        return

    commit = find_windows_commit(wanted)
    if not commit:
        print(f'no helium-windows commit on main pins helium-chromium {wanted[:12]} yet; '
              'wait for helium-windows to catch up', file=sys.stderr)
        sys.exit(NOT_YET)
    print(f'helium-windows {commit[:12]} pins it')
    if args.command == 'bump' and commit != helium_windows:
        git('-C', HELIUM_WINDOWS, 'checkout', '-q', commit)
        git('-C', ROOT_DIR, 'add', 'helium-windows')
        print(f'helium-windows moved to {commit[:12]}; run '
              '`git submodule update --init --recursive helium-windows`')
    elif args.command == 'bump':
        print('already there')


if __name__ == '__main__':
    main()
