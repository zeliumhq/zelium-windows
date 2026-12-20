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

    python -m zelium_windows.tree unpack ARCHIVE [--jobs N] [--seven-zip 7z]

unpacks the tree into the working directory with N (4) 7z x at once: one 7z x is one thread, and
a tree of hundreds of thousands of files leaves the runner's other cores idle. The plan comes
from the zip's central directory: the heaviest directories (by size, and by a share for each
file) are split into their entries, until each part is a small share of the whole, and the parts
go to N lists, each about as heavy as the others (unpack_plan). A list names whole subtrees, so
each 7z x unpacks them as one 7z x of everything would, file times to 100 ns included; that every
entry is in exactly one list is checked against the way 7z matches names before anything runs.
The directories the parts were split from are made by more than one 7z x, so their times are set
from the zip afterwards. When the plan cannot be made (a name 7z might read as something else, say)
or a 7z x fails, one 7z x unpacks the whole tree, as before.
"""

import argparse
import heapq
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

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


# --- Unpacking in parallel. ---

UNPACK_JOBS = 4
# What one more file costs to unpack, as bytes: creating it, its times and its attributes.
ENTRY_WEIGHT = 64 * 1024
# A part may hold at most this share of the tree's weight per job, and the plan has at most
# MAX_PARTS parts: 7z matches every entry against the names of its list.
PART_SHARE = 8
MAX_PARTS = 256
# Names a list holds as they are: no wildcard (7z's are * and ?), no quote, no space or dash at the
# start, no space or dot at the end; anything else is left in a part with its directory.
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.+=,#~@$%&()\[\]{}!'][A-Za-z0-9_.+=,#~@$%&()\[\]{}!' -]*")
# The zip's NTFS extra field (PKWARE's 0x000a) and its attribute of the three FILETIMEs.
_NTFS_EXTRA = 0x000a
_NTFS_TIMES = 0x0001
_FILETIME_EPOCH = 116_444_736_000_000_000  # 1970-01-01 in 100 ns since 1601-01-01


class PlanError(Exception):
    pass


class _Node:
    __slots__ = ('name', 'children', 'weight', 'is_dir', 'info')

    def __init__(self, name):
        self.name = name
        self.children = {}
        self.weight = 0
        self.is_dir = True
        self.info = None


def _safe(name):
    return bool(_SAFE_NAME.fullmatch(name)) and not name.endswith((' ', '.')) \
        and name not in ('.', '..')


def _tree_of(infos):
    root = _Node('')
    for info in infos:
        name = info.filename
        is_dir = name.endswith('/')
        parts = name.rstrip('/').split('/')
        if '\\' in name or not all(parts) or any(part in ('.', '..') for part in parts):
            raise PlanError(f'an entry the plan does not take apart: {name!r}')
        node = root
        for part in parts:
            node = node.children.setdefault(part, _Node(part))
        if node.info is not None:
            raise PlanError(f'two entries {name!r}')
        node.info = info
        node.is_dir = is_dir
        node.weight = 0 if is_dir else info.file_size + ENTRY_WEIGHT

    def total(node):
        # Iteratively, as the tree may be deep.
        order, pending = [], [node]
        while pending:
            current = pending.pop()
            order.append(current)
            pending.extend(current.children.values())
        for current in reversed(order):
            if not current.is_dir and current.children:
                raise PlanError(f'{current.info.filename!r} is a file and a directory')
            if current.is_dir:
                current.weight = (ENTRY_WEIGHT if current.info is not None else 0) + sum(
                    child.weight for child in current.children.values())
        return node.weight

    total(root)
    return root


def _splittable(node):
    """Whether a directory's entries can each go to a list: names 7z takes as they are, and no
    two that 7z in Windows would take for the same"""
    names = list(node.children)
    return bool(names) and all(_safe(name) for name in names) and \
        len({name.casefold() for name in names}) == len(names)


def unpack_plan(infos, jobs=UNPACK_JOBS, max_parts=MAX_PARTS):
    """(lists, split) of the zip entries infos: up to jobs lists of parts, each part a path (a
    tuple of names) that names a whole subtree or a file, and the split directories, as (path,
    ZipInfo or None), whose times are set afterwards. Raises PlanError."""
    root = _tree_of(infos)
    if not root.children:
        raise PlanError('the archive is empty')
    if not _splittable(root):
        raise PlanError('the archive has names the plan does not take apart at its top')
    limit = root.weight / max(1, jobs * PART_SHARE)
    counter = 0
    heap = []
    for child in root.children.values():
        heap.append((-child.weight, counter, (child.name,), child))
        counter += 1
    heapq.heapify(heap)
    parts, split = [], []
    while heap:
        weight, _, path, node = heapq.heappop(heap)
        if (node.is_dir and -weight > limit and _splittable(node) and
                len(heap) + len(parts) + len(node.children) <= max_parts):
            split.append((path, node.info))
            for child in node.children.values():
                heapq.heappush(heap, (-child.weight, counter, path + (child.name,), child))
                counter += 1
        else:
            parts.append((-weight, path))
    # The heaviest part first, to the lightest list.
    lists = [(0, index, []) for index in range(max(1, jobs))]
    for weight, path in sorted(parts, key=lambda item: (-item[0], item[1])):
        load, index, paths = heapq.heappop(lists)
        paths.append(path)
        heapq.heappush(lists, (load + weight, index, paths))
    found = [paths for _, _, paths in sorted(lists, key=lambda item: item[1]) if paths]
    check_plan(infos, found, [path for path, _ in split])
    return found, split


def check_plan(infos, lists, split):
    """Raises PlanError unless 7z x with the lists, one each, unpacks every entry once: a file is
    in a list when one of the list's paths is the start of its own, as 7z matches names (without
    case, as in Windows); the directories split need not be."""
    owner = {}
    for index, paths in enumerate(lists):
        for path in paths:
            key = tuple(name.casefold() for name in path)
            if key in owner:
                raise PlanError(f'{"/".join(path)} is in two lists')
            owner[key] = index
    split = {tuple(name.casefold() for name in path) for path in split}
    for info in infos:
        parts = tuple(name.casefold() for name in info.filename.rstrip('/').split('/'))
        matches = [parts[:end] for end in range(1, len(parts) + 1) if parts[:end] in owner]
        if len(matches) > 1:
            raise PlanError(f'{info.filename} is in more than one part')
        if not matches and not (info.is_dir() and parts in split):
            raise PlanError(f'{info.filename} is in no list')


def ntfs_times(info):
    """(atime_ns, mtime_ns) of a zip entry's NTFS extra field, or None"""
    extra = info.extra
    offset = 0
    while offset + 4 <= len(extra):
        header, size = struct.unpack_from('<HH', extra, offset)
        body = extra[offset + 4:offset + 4 + size]
        offset += 4 + size
        if header != _NTFS_EXTRA or len(body) < 4:
            continue
        inner = 4  # reserved
        while inner + 4 <= len(body):
            tag, length = struct.unpack_from('<HH', body, inner)
            if tag == _NTFS_TIMES and length >= 24 and inner + 4 + 24 <= len(body):
                mtime, atime, _ = struct.unpack_from('<QQQ', body, inner + 4)
                return ((atime - _FILETIME_EPOCH) * 100, (mtime - _FILETIME_EPOCH) * 100)
            inner += 4 + length
    return None


def restore_times(split, directory='.'):
    """Sets the times of the split directories from their zip entries; returns how many"""
    count = 0
    for path, info in split:
        times = ntfs_times(info) if info is not None else None
        if times is None:
            continue
        os.utime(os.path.join(directory, *path), ns=times)
        count += 1
    return count


def _seven_zip_command(seven_zip, archive, *names):
    return [seven_zip, 'x', archive, '-y', '-bso0', '-bsp0', *names]


def unpack(archive, jobs=UNPACK_JOBS, seven_zip='7z', runner=subprocess.Popen, run=subprocess.run):
    """Unpacks archive into the working directory with up to jobs 7z x at once (see above)"""
    started = time.monotonic()
    try:
        with zipfile.ZipFile(archive) as opened:
            infos = opened.infolist()
        lists, split = unpack_plan(infos, jobs) if jobs > 1 else ([], [])
    except (OSError, zipfile.BadZipFile, PlanError) as error:
        print(f'::warning::Unpacking with one 7z x: no plan for {archive}: {error}', flush=True)
        lists, split = [], []
    if len(lists) > 1:
        temp = tempfile.mkdtemp(prefix='zelium-unpack-')
        try:
            processes = []
            for index, paths in enumerate(lists):
                listfile = os.path.join(temp, f'list-{index}.txt')
                with open(listfile, 'w', encoding='utf-8', newline='\r\n') as stream:
                    stream.writelines(os.sep.join(path) + '\n' for path in paths)
                processes.append(runner(_seven_zip_command(seven_zip, archive, '-scsUTF-8',
                                                           f'@{listfile}')))
            codes = [process.wait() for process in processes]
        finally:
            shutil.rmtree(temp, ignore_errors=True)
        if not any(codes):
            restored = restore_times(split)
            print(f'Unpacked {len(infos)} entries with {len(lists)} 7z x at once in '
                  f'{(time.monotonic() - started) / 60:.1f} minutes; the times of {restored} '
                  'split directories set from the zip', flush=True)
            return
        print(f'::warning::A 7z x of the plan failed ({codes}); unpacking with one 7z x',
              flush=True)
    code = run(_seven_zip_command(seven_zip, archive), check=False).returncode
    if code:
        raise SystemExit(f'7z failed: {code}')


def main():
    parser = argparse.ArgumentParser(prog='python -m zelium_windows.tree',
                                     description=__doc__.split('\n\n', 1)[0])
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('links', 'mark', 'check'):
        commands.add_parser(command).add_argument('root', metavar='DIR')
    command = commands.add_parser('unpack')
    command.add_argument('archive')
    command.add_argument('--jobs', type=int, default=UNPACK_JOBS)
    command.add_argument('--seven-zip', default='7z')
    args = parser.parse_args()
    if args.command == 'unpack':
        unpack(args.archive, args.jobs, args.seven_zip)
    elif args.command == 'links':
        remove_unreadable_links(args.root)
    elif args.command == 'mark':
        print(f'{os.path.join(args.root, MARKER)}: mtime {write_marker(args.root)} ns', flush=True)
    else:
        problem = check_marker(args.root)
        if problem:
            print(f'::error::The tree lost its file times on the way: {problem}. siso would '
                  'rebuild all of it.', flush=True)
            sys.exit(1)
        print(f'File times kept to 100 ns ({os.path.join(args.root, MARKER)})', flush=True)


if __name__ == '__main__':
    main()
