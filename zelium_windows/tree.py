# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Making the tree that a CI stage packs for the next one fit to pack (see .github/actions/stage).

The Chromium tarballs hold symbolic links, and 7-Zip extracts each as a Windows symbolic link of
the file kind, whatever it points at: it takes the kind from the archive item, and a tar link is
never a directory. 7z a (without -snl) packs a link as a copy of what it points at, so it opens
the target as a file. A link to a directory fails with "Access is denied", one whose target the
tarballs do not have with "cannot find the file"; 7z leaves both out and exits with 1, its
warning. Chromium 159 has 14 such links, in test data and in third-party code that Zelium does
not build.

    python -m zelium_windows.tree DIR

removes the links under DIR that 7z a cannot read through and lists them, so that packing the
tree warns only of a real problem. Links it can read are kept, and packed as copies as before.
"""

import os
import stat
import sys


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


def main():
    if len(sys.argv) != 2:
        sys.exit('usage: python -m zelium_windows.tree DIR')
    links = unreadable_links(sys.argv[1])
    print(f'Links that 7z cannot read through: {len(links)}', flush=True)
    for path, error in links:
        try:
            # In Windows this removes a link of the directory kind as well (RemoveDirectoryW).
            os.unlink(path)
            print(f'  removed {path} ({error})', flush=True)
        except OSError as unlink_error:
            print(f'::warning::Could not remove {path} ({error}): {unlink_error}', flush=True)


if __name__ == '__main__':
    main()
