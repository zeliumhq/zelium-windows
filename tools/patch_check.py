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
  5. Helium's domain substitution of the files above, then zelium's scripts/apply_i18n.py over
     every .grd, .grdp and .xtb file, as build.py runs them (zelium_windows/strings.py), and a
     check that every .xtb file listed by a .grd that the patches and overlays touch is there
     (zelium_strings.grd's are written by apply_i18n.py): grit stops the build at the first one
     that is missing. zelium's own Linux build runs no domain substitution, so this is where it
     meets zelium's changes.

Nothing is compiled. It needs Python 3.10+, zstd and GNU patch on PATH. A download that breaks
off or comes out wrong is read again (zelium_ci.retry).

    tools/patch_check.py [--zelium DIR] [--cache DIR] [--keep DIR] [--no-strings]
"""

import argparse
import hashlib
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
import zipfile
import zlib
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import HELIUM_REPO, HELIUM_WINDOWS, ROOT_DIR, WINDOWS_PATCHES, ZELIUM_DIR
from zelium_windows import strings
from zelium_ci import retry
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


class StreamError(RuntimeError):
    """A download that broke off or came out wrong; another attempt may get it whole"""


# What another attempt at a download may get past.
_RETRY_ERRORS = retry.NETWORK_ERRORS + (StreamError,)
# What a decompressor or tarfile raises on a stream that ends early or is damaged.
_ARCHIVE_ERRORS = (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError)


def _open(url):
    request = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
    return urllib.request.urlopen(request, timeout=120)  # pylint: disable=consider-using-with


def _content_length(response):
    """The length the server announced, or None"""
    length = response.headers.get('Content-Length')
    return int(length) if length and length.isdigit() else None


def _read_text(url):
    # read() of the whole body raises IncompleteRead when it is shorter than announced.
    with _open(url) as response:
        return response.read().decode()


def expected_sha256(props):
    hashes = props.hashes
    if 'sha256' in hashes:
        return hashes['sha256'].lower()
    if 'hash_url' in hashes:
        _kind, name, url = hashes['hash_url']
        archive = name.removesuffix('.hashes')
        text = retry.call(lambda: _read_text(url), f'Fetching {url}')
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == 'sha256' and parts[2] == archive:
                return parts[1].lower()
        raise ValueError(f'no sha256 for {archive} in {url}')
    return None


class _Feeder(threading.Thread):
    """Copies a download into a pipe, hashing it (and keeping a copy when given a file)

    read(n) of an HTTP response ends quietly when the connection drops, so the bytes received
    are checked against the announced length.
    """

    def __init__(self, source, sink, keep=None, length=None):
        super().__init__(daemon=True)
        self.source, self.sink, self.keep, self.length = source, sink, keep, length
        self.digest = hashlib.sha256()
        self.received = 0
        self.error = None

    def run(self):
        try:
            while chunk := self.source.read(_CHUNK):
                self.digest.update(chunk)
                self.received += len(chunk)
                if self.keep:
                    self.keep.write(chunk)
                self.sink.write(chunk)
            if self.length is not None and self.received != self.length:
                raise StreamError(f'the download broke off after {self.received} of '
                                  f'{self.length} bytes')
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


def _extract_members(stream, strip, output, wanted, tree):
    found = set()
    with tarfile.open(fileobj=stream, mode='r|*') as tar:
        for member in tar:
            rel = _relative(member.name, strip, output)
            if rel in wanted and (member.isfile() or member.issym()):
                _write_member(tar, member, tree / rel)
                found.add(rel)
    return found


class _TarStream:
    """A download, or its cached copy, piped through zstd when it is compressed so, for tarfile"""

    def __init__(self, filename, source, keep, length):
        self.filename = filename
        self.decompress = None
        if filename.endswith('.zst'):
            self.decompress = subprocess.Popen(  # pylint: disable=consider-using-with
                ['zstd', '-dc', '-q'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.feeder = _Feeder(source, self.decompress.stdin, keep, length)
            self.stream = self.decompress.stdout
        else:
            # tarfile decompresses gzip and xz itself ('r|*').
            read_fd, write_fd = os.pipe()
            self.stream = os.fdopen(read_fd, 'rb')
            self.feeder = _Feeder(source, os.fdopen(write_fd, 'wb'), keep, length)
        self.feeder.start()

    def failure(self, error):
        """The StreamError for an archive tarfile could not read, naming what broke it"""
        # A download that breaks off cuts the archive short; zstd fails on it, tarfile after.
        cause = self.feeder.error
        if cause is None or isinstance(cause, BrokenPipeError):
            code = None
            if self.decompress:
                try:
                    code = self.decompress.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            cause = f'zstd exited with {code}' if code else error
        return StreamError(f'{self.filename}: {cause}')

    def finish(self, sha256):
        """Waits for the end of the stream and checks it: whole, decompressed, as published"""
        # Read what tarfile left (the end-of-archive padding), so the hash covers all of it.
        while self.stream.read(_CHUNK):
            pass
        self.feeder.join()
        if self.feeder.error:
            raise StreamError(f'{self.filename}: {self.feeder.error}') from self.feeder.error
        if self.decompress and self.decompress.wait():
            raise StreamError(f'{self.filename}: zstd exited with {self.decompress.returncode}')
        actual = self.feeder.digest.hexdigest()
        if sha256 and actual != sha256:
            raise StreamError(f'{self.filename}: sha256 {actual}, expected {sha256}')

    def close(self):
        """Stops what still runs after a failure: zstd, and the feeder writing into it"""
        if self.decompress and self.decompress.poll() is None:
            self.decompress.kill()
            self.decompress.wait()
        self.stream.close()
        self.feeder.join(timeout=30)


def _extract_tar_once(url, filename, strip, output, wanted, tree, sha256, cache):
    cached = cache / filename if cache else None
    partial = Path(f'{cached}.part') if cached else None
    from_cache = bool(cached and cached.is_file())
    keep = None
    if from_cache:
        print(f'Reading {cached}', flush=True)
        source, length = open(cached, 'rb'), None  # pylint: disable=consider-using-with
    else:
        print(f'Streaming {url}', flush=True)
        source = _open(url)
        length = _content_length(source)
        if cached:
            keep = open(partial, 'wb')  # pylint: disable=consider-using-with

    tar_stream = None
    damaged = False
    try:
        tar_stream = _TarStream(filename, source, keep, length)
        try:
            found = _extract_members(tar_stream.stream, strip, output, wanted, tree)
        except _ARCHIVE_ERRORS as error:
            raise tar_stream.failure(error) from error
        tar_stream.finish(sha256)
        if keep:
            keep.close()
            partial.rename(cached)
        print(f'  {len(found)} files from {filename} '
              f'(sha256 {"ok" if sha256 else "not published"})', flush=True)
        return found
    except Exception:
        damaged = True
        raise
    finally:
        if tar_stream:
            tar_stream.close()
        source.close()
        if keep:
            keep.close()
        if partial:
            partial.unlink(missing_ok=True)
        if damaged and from_cache:
            # The next attempt downloads it again.
            cached.unlink(missing_ok=True)


def extract_tar(url, filename, strip, output, wanted, tree, sha256, cache):
    """Streams a tar archive and extracts the wanted members under tree/output

    A stream that breaks off is read again from the start; the members extracted already are
    written again.
    """
    return retry.call(
        lambda: _extract_tar_once(url, filename, strip, output, wanted, tree, sha256, cache),
        f'Reading {filename}', errors=_RETRY_ERRORS)


def _download(url, path):
    """Downloads url to path, by way of a .part file, so that a broken transfer leaves none"""
    partial = path.with_name(path.name + '.part')
    try:
        with _open(url) as response, open(partial, 'wb') as out:
            length = _content_length(response)
            shutil.copyfileobj(response, out, _CHUNK)
        received = partial.stat().st_size
        if length is not None and received != length:
            raise StreamError(f'{url}: the download broke off after {received} of {length} bytes')
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _extract_zip_once(url, filename, strip, output, wanted, tree, sha256, path):
    if not path.is_file():
        print(f'Downloading {url}', flush=True)
        _download(url, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if sha256 and digest != sha256:
        # An error page or a damaged transfer: the next attempt downloads it again.
        path.unlink()
        raise StreamError(f'{filename}: sha256 {digest}, expected {sha256}')
    found = set()
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                rel = _relative(info.filename, strip, output)
                if rel in wanted and not info.is_dir():
                    target = tree / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(info))
                    found.add(rel)
    except zipfile.BadZipFile as error:
        path.unlink()
        raise StreamError(f'{filename}: {error}') from error
    print(f'  {len(found)} files from {filename} (sha256 {"ok" if sha256 else "not published"})',
          flush=True)
    return found


def extract_zip(url, filename, strip, output, wanted, tree, sha256, cache):
    """Downloads a zip archive and extracts the wanted members under tree/output"""
    with tempfile.TemporaryDirectory() as temp:
        path = cache / filename if cache else Path(temp) / filename
        return retry.call(
            lambda: _extract_zip_once(url, filename, strip, output, wanted, tree, sha256, path),
            f'Downloading {filename}', errors=_RETRY_ERRORS)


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


def check_strings(tree, temp, zelium_dir, grds):
    """The Windows build's string rewrites: domain substitution of the files here, translations.

    Returns how many files the domain substitution went over. Exits when one of grds lists an
    .xtb file that the tree does not have."""
    present = [line for line in strings.DOMAIN_FILES.read_text().splitlines()
               if line and (tree / line).is_file()]
    domain_files = Path(temp) / 'domain_substitution.list'
    domain_files.write_text('\n'.join(present) + '\n')
    try:
        strings.substitute(tree, zelium_dir, domain_files)
    except strings.TranslationError as exc:
        sys.exit(f'FAILED: {exc}')

    missing = strings.missing_translations(tree, grds)
    for grd, xtb in missing:
        print(f'{grd} lists {xtb}, which is not there', flush=True)
    if missing:
        sys.exit(f'FAILED: {len(missing)} translation files missing; grit would stop the build')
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
            # The .grd files of Chromium that no patch touches have their translations in the
            # archives, or are not built for Windows (Android's, iOS's, test data).
            grds = sorted(path for path in wanted.paths
                          if path.endswith('.grd') and (tree / path).is_file())
            domains = check_strings(tree, temp, zelium_dir, grds)
            print(f'OK: domain substitution ({domains} files) and translations went through; '
                  f'the {len(grds)} .grd files that patches and overlays touch have every .xtb '
                  'file they list', flush=True)


if __name__ == '__main__':
    main()
