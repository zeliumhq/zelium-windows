# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Handing the tree from one CI stage to the next (see .github/actions/stage).

A stage that does not finish packs its whole tree (src, with out/Default in it) with 7z, and the
next one unpacks it and builds on where siso stopped. siso compares each file's mtime exactly
with the one in .siso_fs_state and .siso_deps, and builds again whatever differs, so the file
times must survive the trip to the 100 ns of NTFS: 7z a -mtc=on stores them, 7z x restores them.

    python -m zelium_windows.tree links DIR

removes the links under DIR that 7z a cannot read through, and lists them. The Chromium tarballs
hold symbolic links, and 7-Zip extracts each as a Windows symbolic link of the file kind,
whatever it points at: it takes the kind from the archive item, and a tar link is never a
directory. 7z a (without -snl) packs a link as a copy of what it points at, so it opens the
target as a file. A link to a directory fails with "Access is denied", one whose target the
tarballs do not have with "cannot find the file"; 7z leaves both out and exits with 1, its
warning. Chromium 159 has 14 such links, in test data and in third-party code that Zelium does
not build. Links 7z can read are kept, and packed as copies as before.

    python -m zelium_windows.tree mark DIR

writes DIR/.zelium-mtime-marker just before packing: a file that holds its own mtime, which has
digits down to 100 ns.

    python -m zelium_windows.tree check DIR

after unpacking, exits with 1 unless the marker still has that mtime. A tree whose file times
were rounded on the way (to seconds, say) would make siso rebuild all of it, which no stage has
the time for; this finds it before the build starts.
"""

import os
import stat
import sys
import time

MARKER = '.zelium-mtime-marker'

# The marker's fraction of a second: 0.1234567 s, which rounding to anything coarser than NTFS'
# 100 ns (milliseconds, microseconds, a DOS or Unix time) changes.
_MARKER_FRACTION_NS = 123_456_700


def _attributes(entry):
    """The Windows attributes of the entry itself (0 elsewhere)"""
    return getattr(entry.stat(follow_symlinks=False), 'st_file_attributes', 0)


def _is_link(entry):
    """A symbolic link, or in Windows any reparse point (a junction too)"""
    return entry.is_symlink() or bool(_attributes(entry) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _read_error(entry):
    """Why 7z a cannot read through the link, or None if it can

    7z opens a link of the file kind as a file and lists one of the directory kind; in Windows
    the kind is the link's own, elsewhere its target's.
    """
    if os.name == 'nt':
        is_directory = bool(_attributes(entry) & stat.FILE_ATTRIBUTE_DIRECTORY)
    else:
        is_directory = entry.is_dir()
    try:
        if is_directory:
            with os.scandir(entry.path):
                pass
        else:
            with open(entry.path, 'rb'):
                pass
    except OSError as error:
        return error.strerror or str(error)
    return None


def unreadable_links(root):
    """(path, error) for each link under root that 7z a cannot read; links are not entered"""
    found = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if _is_link(entry):
                    error = _read_error(entry)
                    if error:
                        found.append((entry.path, error))
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
    return sorted(found)


def remove_unreadable_links(root):
    """Removes and lists the links under root that 7z a cannot read through"""
    links = unreadable_links(root)
    print(f'Links that 7z cannot read through: {len(links)}', flush=True)
    for path, error in links:
        try:
            # In Windows this removes a link of the directory kind as well (RemoveDirectoryW).
            os.unlink(path)
            print(f'  removed {path} ({error})', flush=True)
        except OSError as unlink_error:
            print(f'::warning::Could not remove {path} ({error}): {unlink_error}', flush=True)


def write_marker(root, now_ns=None):
    """Writes root/MARKER, which holds its own mtime in ns, and returns that mtime"""
    now_ns = time.time_ns() if now_ns is None else now_ns
    mtime_ns = now_ns // 10**9 * 10**9 + _MARKER_FRACTION_NS
    path = os.path.join(root, MARKER)
    with open(path, 'w', encoding='ascii') as marker:
        marker.write(f'{mtime_ns}\n')
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return mtime_ns


def check_marker(root):
    """None when root/MARKER kept the mtime it holds, else what is wrong"""
    path = os.path.join(root, MARKER)
    try:
        with open(path, encoding='ascii') as marker:
            packed = int(marker.read().strip())
        unpacked = os.stat(path).st_mtime_ns
    except (OSError, ValueError) as error:
        return f'cannot read the mtime marker {path}: {error}'
    if unpacked != packed:
        return (f'{path} was packed with mtime {packed} ns and unpacked with {unpacked} ns '
                f'({(unpacked - packed) / 1e9:+.7f} s)')
    return None


def main():
    commands = ('links', 'mark', 'check')
    if len(sys.argv) != 3 or sys.argv[1] not in commands:
        sys.exit(f'usage: python -m zelium_windows.tree {{{",".join(commands)}}} DIR')
    command, root = sys.argv[1:]
    if command == 'links':
        remove_unreadable_links(root)
    elif command == 'mark':
        print(f'{os.path.join(root, MARKER)}: mtime {write_marker(root)} ns', flush=True)
    else:
        problem = check_marker(root)
        if problem:
            print(f'::error::The tree lost its file times on the way: {problem}. siso would '
                  'rebuild all of it.', flush=True)
            sys.exit(1)
        print(f'File times kept to 100 ns ({os.path.join(root, MARKER)})', flush=True)


if __name__ == '__main__':
    main()
