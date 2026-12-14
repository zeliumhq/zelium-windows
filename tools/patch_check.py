#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Checks, on Linux and in minutes, that the Windows build's source preparation goes through.

A Windows stage costs hours before it reaches the first compile error, and a patch that does not
apply fails it at the very start. This check runs the preparation the Windows build runs, in its
order, on only the files it touches, streamed out of the same archives (checked against their
published sha256):

  1. helium-chromium's series, and its chromium/ files (Helium's patch tool, as helium-windows)
  2. helium-windows' series
  3. zelium's series with --fuzz=0, then zelium's chromium/ files
  4. this repository's Windows-only series with --fuzz=0
  5. Helium's domain substitution of the files above and Helium's translations over every .grd,
     .grdp and .xtb file (zelium_windows/strings.py says why without the name substitution).
     zelium's own Linux build runs neither, so this is where they meet zelium's changes.

Nothing is compiled. It needs Python 3.10+, zstd and GNU patch on PATH.

    tools/patch_check.py [--zelium DIR] [--cache DIR] [--keep DIR] [--no-strings]
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import HELIUM_REPO, HELIUM_WINDOWS, ROOT_DIR, WINDOWS_PATCHES, ZELIUM_DIR
from zelium_windows import strings
from zelium_windows.patching import PatchError, apply_zelium, read_series, touched_files

import downloads  # helium-chromium/utils
import patches as helium_patches  # helium-chromium/utils

_CHUNK = 1 << 20
_USER_AGENT = 'zelium-windows-patch-check'
_STRING_FILES = ('.grd', '.grdp', '.xtb')


class Wanted:
    """The tree paths to extract: those patches and overlays touch, and string files if asked"""

    def __init__(self, paths, string_files):
        self.paths = paths
        self.string_files = string_files

    def __contains__(self, path):
        if path in self.paths:
            return True
        # The translations fingerprint messages with grit's own code.
        return self.string_files and (path.endswith(_STRING_FILES)
                                      or path.startswith('tools/grit/'))

    def under(self, directory):
        return self.string_files or any(p.startswith(directory + '/') for p in self.paths)


def _series_files(patches_dir):
    files = set()
    for name in read_series(patches_dir):
        files |= touched_files(Path(patches_dir) / name)
    return files


def _overlay_files(directory):
    directory = Path(directory)
    if not directory.is_dir():
        return set()
    return {p.relative_to(directory).as_posix() for p in directory.rglob('*') if p.is_file()}


def touched_paths(zelium_dir):
    """Every tree path a patch touches or an overlay copies over"""
    files = set()
    for patches_dir in (HELIUM_REPO / 'patches', HELIUM_WINDOWS / 'patches',
                        zelium_dir / 'patches', WINDOWS_PATCHES):
        files |= _series_files(patches_dir)
    for overlay in (HELIUM_REPO / 'chromium', zelium_dir / 'chromium', ROOT_DIR / 'chromium'):
        files |= _overlay_files(overlay)
    files.discard('dev/null')
    return files


def _open(url):
    request = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
    return urllib.request.urlopen(request, timeout=120)  # pylint: disable=consider-using-with


def expected_sha256(props):
    hashes = props.hashes
    if 'sha256' in hashes:
        return hashes['sha256'].lower()
    if 'hash_url' in hashes:
        _kind, name, url = hashes['hash_url']
        archive = name.removesuffix('.hashes')
        with _open(url) as response:
            for line in response.read().decode().splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[0] == 'sha256' and parts[2] == archive:
                    return parts[1].lower()
        raise ValueError(f'no sha256 for {archive} in {url}')
    return None


class _Feeder(threading.Thread):
    """Copies a download into a pipe, hashing it (and keeping a copy when given a file)"""

    def __init__(self, source, sink, keep=None):
        super().__init__(daemon=True)
        self.source, self.sink, self.keep = source, sink, keep
        self.digest = hashlib.sha256()
        self.error = None

    def run(self):
        try:
            while chunk := self.source.read(_CHUNK):
                self.digest.update(chunk)
                if self.keep:
                    self.keep.write(chunk)
                self.sink.write(chunk)
        except Exception as exc:  # pylint: disable=broad-except
            self.error = exc
        finally:
            try:
                self.sink.close()
            except OSError:
                pass


def _relative(name, strip, output):
    parts = PurePosixPath(name).parts
    if strip and parts and parts[0] == strip:
        parts = parts[1:]
    rel = PurePosixPath(*parts).as_posix() if parts else ''
    if output:
        rel = f'{output}/{rel}' if rel else output
    return rel


def _write_member(tar, member, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.exists():
        target.unlink()
    if member.issym():
        target.symlink_to(member.linkname)
        return
    with tar.extractfile(member) as source, open(target, 'wb') as out:
        shutil.copyfileobj(source, out, _CHUNK)
    target.chmod(member.mode & 0o777 | 0o600)


def extract_tar(url, filename, strip, output, wanted, tree, sha256, cache):
    """Streams a tar archive and extracts the wanted members under tree/output"""
    cached = cache / filename if cache else None
    keep = None
    if cached and cached.is_file():
        print(f'Reading {cached}', flush=True)
        source = open(cached, 'rb')  # pylint: disable=consider-using-with
    else:
        print(f'Streaming {url}', flush=True)
        source = _open(url)
        if cached:
            keep = open(str(cached) + '.part', 'wb')  # pylint: disable=consider-using-with

    decompress = None
    if filename.endswith('.zst'):
        decompress = subprocess.Popen(['zstd', '-dc', '-q'], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE)
        feeder = _Feeder(source, decompress.stdin, keep)
        stream = decompress.stdout
    else:
        # tarfile decompresses gzip and xz itself ('r|*').
        read_fd, write_fd = os.pipe()
        stream = os.fdopen(read_fd, 'rb')
        feeder = _Feeder(source, os.fdopen(write_fd, 'wb'), keep)
    feeder.start()

    found = set()
    with tarfile.open(fileobj=stream, mode='r|*') as tar:
        for member in tar:
            rel = _relative(member.name, strip, output)
            if rel in wanted and (member.isfile() or member.issym()):
                _write_member(tar, member, tree / rel)
                found.add(rel)
    # Read what tarfile left (the end-of-archive padding), so the hash covers all of it.
    while stream.read(_CHUNK):
        pass
    feeder.join()
    if decompress and decompress.wait():
        raise RuntimeError(f'zstd failed on {filename}')
    source.close()
    if keep:
        keep.close()
    if feeder.error:
        raise feeder.error
    actual = feeder.digest.hexdigest()
    if sha256 and actual != sha256:
        raise ValueError(f'{filename}: sha256 {actual}, expected {sha256}')
    if keep:
        Path(str(cached) + '.part').rename(cached)
    print(f'  {len(found)} files from {filename} (sha256 {"ok" if sha256 else "not published"})',
          flush=True)
    return found


def extract_zip(url, filename, strip, output, wanted, tree, sha256, cache):
    """Downloads a zip archive and extracts the wanted members under tree/output"""
    with tempfile.TemporaryDirectory() as temp:
        path = cache / filename if cache else Path(temp) / filename
        if not path.is_file():
            print(f'Downloading {url}', flush=True)
            with _open(url) as response, open(path, 'wb') as out:
                shutil.copyfileobj(response, out, _CHUNK)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if sha256 and digest != sha256:
            raise ValueError(f'{filename}: sha256 {digest}, expected {sha256}')
        found = set()
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                rel = _relative(info.filename, strip, output)
                if rel in wanted and not info.is_dir():
                    target = tree / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(info))
                    found.add(rel)
        print(f'  {len(found)} files from {filename} (sha256 ok)', flush=True)
        return found


def fetch(tree, wanted, cache):
    """Extracts the wanted files of every download the Windows x64 build unpacks"""
    info = downloads.DownloadInfo([
        HELIUM_REPO / 'downloads.ini',
        HELIUM_WINDOWS / 'downloads.x64.ini',
        HELIUM_WINDOWS / 'downloads.ini',
        HELIUM_REPO / 'deps.ini',
    ])
    for section in info:
        props = info[section]
        output = PurePosixPath(props.output_path).as_posix()
        output = '' if output == '.' else output
        filename = props.download_filename
        if output and not wanted.under(output):
            continue
        args = (props.url, filename, props.strip_leading_dirs, output, wanted, tree,
                expected_sha256(props), cache)
        if '.tar' in filename or filename.endswith(('.tgz', '.txz')):
            extract_tar(*args)
        elif filename.endswith('.zip'):
            extract_zip(*args)
        elif output and wanted.paths and any(p.startswith(output + '/') for p in wanted.paths):
            raise ValueError(f'[{section}] {filename}: patches touch it, but it is no tar or zip')


def check_strings(tree, temp):
    """The Windows build's string rewrites: domain substitution of the files here, translations"""
    present = [line for line in strings.DOMAIN_FILES.read_text().splitlines()
               if line and (tree / line).is_file()]
    domain_files = Path(temp) / 'domain_substitution.list'
    domain_files.write_text('\n'.join(present) + '\n')
    strings.substitute(tree, domain_files)
    return len(present)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--zelium', type=Path, default=ZELIUM_DIR,
                        help='zeliumhq/zelium checkout. Default: %(default)s')
    parser.add_argument('--cache', type=Path, help='Keep downloaded archives here and reuse them')
    parser.add_argument('--keep', type=Path,
                        help='Build the partial tree here and keep it (must not exist)')
    parser.add_argument('--no-strings', dest='strings', action='store_false',
                        help='Skip the domain substitution and translations (step 5)')
    args = parser.parse_args()

    zelium_dir = args.zelium.resolve()
    if not (zelium_dir / 'patches' / 'series').is_file():
        parser.error(f'no zelium checkout at {zelium_dir}')
    if args.cache:
        args.cache.mkdir(parents=True, exist_ok=True)
    if args.keep and args.keep.exists():
        parser.error(f'{args.keep} exists')

    with tempfile.TemporaryDirectory(prefix='zelium-patch-check-') as temp:
        tree = args.keep.resolve() if args.keep else Path(temp) / 'src'
        tree.mkdir(parents=True)

        wanted = Wanted(touched_paths(zelium_dir), args.strings)
        print(f'{len(wanted.paths)} files touched by the patch series and overlays'
              f'{", and every string file" if args.strings else ""}', flush=True)
        fetch(tree, wanted, args.cache)

        patch_bin = Path(shutil.which('patch') or 'patch')
        try:
            for patches_dir in (HELIUM_REPO / 'patches', HELIUM_WINDOWS / 'patches'):
                helium_patches.apply_patches(
                    helium_patches.generate_patches_from_series(patches_dir, resolve=True),
                    tree,
                    patch_bin_path=patch_bin)
            applied = apply_zelium(tree, zelium_dir, patch_bin)
        except (PatchError, subprocess.CalledProcessError, RuntimeError) as exc:
            sys.exit(f'FAILED: {exc}')
        windows = len(read_series(WINDOWS_PATCHES))
        print(f'OK: all patches apply ({len(applied) - windows} of zelium\'s and {windows} '
              'Windows-only with --fuzz=0)', flush=True)

        if args.strings:
            domains = check_strings(tree, temp)
            print(f'OK: domain substitution ({domains} files) and translations went through',
                  flush=True)


if __name__ == '__main__':
    main()
