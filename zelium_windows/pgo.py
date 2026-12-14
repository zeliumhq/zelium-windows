# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The PGO profile of the official Windows build: Helium's, else the one Chromium pins.

An official Windows build optimizes with a PGO profile (chrome_pgo_phase=2 is Chromium's default
for is_official_build). helium-windows' scripts/gn.py downloads Helium's own profile from
pgo.helium.computer and sets pgo_data_path to it when one is published for this Chromium version
and architecture. When none is (windows-arm64 so far, and x64 right after a Chromium bump), GN
asks tools/update_pgo_profiles.py for the profile that chrome/build/<target>.pgo.txt names, which
only a gclient checkout with checkout_pgo_profiles has, and `gn gen` fails inside that script.

Here that profile is downloaded from Chromium's public bucket instead, and pgo_data_path points
at it. An official build that can have neither profile stops before anything is built.
"""

import base64
import hashlib
import http.client
import os
import re
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

# Where Chromium's DEPS hooks fetch the profiles from (gs://chromium-optimization-profiles).
GOOGLE_BUCKET = 'https://storage.googleapis.com/chromium-optimization-profiles/pgo_profiles'

# Under the source tree: where update_pgo_profiles.py keeps the profiles, and its state files.
PROFILE_DIR = Path('chrome', 'build', 'pgo_profiles')
STATE_DIR = Path('chrome', 'build')

# An indexed LLVM profile (llvm-profdata merge output) starts with this.
PROFDATA_MAGIC = b'\xfflprofi\x81'

_PROFILE_NAME = re.compile(r'[A-Za-z0-9._-]+\.profdata')
_CHUNK = 1 << 20


class PgoProfileError(RuntimeError):
    """An official build has no PGO profile to optimize with"""


def target(arm):
    """update_pgo_profiles.py's --target, as build/config/compiler/pgo/BUILD.gn picks it"""
    return 'win-arm64' if arm else 'win64'


def gn_value(value):
    """The string inside a GN string literal"""
    return value.strip().strip('"')


def is_profile(path):
    """Whether path is a non-empty indexed LLVM profile"""
    try:
        with open(path, 'rb') as stream:
            return stream.read(len(PROFDATA_MAGIC)) == PROFDATA_MAGIC
    except OSError:
        return False


def source_path(source_tree, gn_path):
    """The file a source-absolute GN path (//...) names, or an absolute path as it is"""
    gn_path = gn_value(gn_path)
    if gn_path.startswith('//'):
        return Path(source_tree, *gn_path[2:].split('/'))
    return Path(gn_path)


def google_profile_name(source_tree, arm):
    """The profile chrome/build/<target>.pgo.txt pins for this Chromium version"""
    state = Path(source_tree, STATE_DIR, f'{target(arm)}.pgo.txt')
    try:
        name = state.read_text(encoding='utf-8').strip()
    except OSError as error:
        raise PgoProfileError(f'cannot read {state}: {error}') from error
    if not _PROFILE_NAME.fullmatch(name):
        raise PgoProfileError(f'{state} does not name a .profdata file: {name!r}')
    return name


def _md5_header(response):
    """The base64 MD5 that Cloud Storage sends in x-goog-hash, or None"""
    for header in response.headers.get_all('x-goog-hash') or ():
        for part in header.split(','):
            kind, _, value = part.strip().partition('=')
            if kind == 'md5':
                return value
    return None


def _download_once(url, output, timeout):
    """Downloads url to output, checked against the length and MD5 that Cloud Storage sends"""
    # Cloud Storage keeps the profiles gzipped. Asking for gzip gets the stored bytes, which the
    # MD5 in x-goog-hash covers, and about a fifth of the transfer.
    request = urllib.request.Request(url, headers={'Accept-Encoding': 'gzip'})
    partial = output.with_name(output.name + '.part')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            encoding = (response.headers.get('Content-Encoding') or '').lower()
            stored_encoding = (response.headers.get('x-goog-stored-content-encoding') or
                               encoding).lower()
            expected_md5 = _md5_header(response) if encoding == stored_encoding else None
            length = response.headers.get('Content-Length')
            if encoding not in ('', 'identity', 'gzip'):
                raise PgoProfileError(f'{url} came with an unknown Content-Encoding: {encoding}')

            md5 = hashlib.md5(usedforsecurity=False)
            received = 0
            inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == 'gzip' else None
            with open(partial, 'wb') as stream:
                while chunk := response.read(_CHUNK):
                    md5.update(chunk)
                    received += len(chunk)
                    stream.write(inflate.decompress(chunk) if inflate else chunk)
                if inflate:
                    stream.write(inflate.flush())
                    if not inflate.eof:
                        raise PgoProfileError(f'{url}: the gzip stream is truncated')

        if length is not None and received != int(length):
            raise PgoProfileError(f'{url}: got {received} bytes of {length}')
        if expected_md5 and base64.b64encode(md5.digest()).decode() != expected_md5:
            raise PgoProfileError(f'{url}: the MD5 does not match x-goog-hash')
        if not is_profile(partial):
            raise PgoProfileError(f'{url} is not an indexed LLVM profile')
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)


def download(url, output, timeout=120, retries=3):
    """Downloads a profile, trying again when the network fails; a 4xx answer is final"""
    for attempt in range(retries):
        try:
            _download_once(url, output, timeout)
            return
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == retries - 1:
                raise PgoProfileError(f'{url}: HTTP {error.code} {error.reason}') from error
        except (OSError, http.client.HTTPException, zlib.error, PgoProfileError) as error:
            if attempt == retries - 1:
                if isinstance(error, PgoProfileError):
                    raise
                raise PgoProfileError(f'{url}: {error}') from error
        print(f'PGO: download failed, trying again: {url}', flush=True)
        time.sleep(5 * (attempt + 1))


def fetch_google_profile(source_tree, arm, bucket=None):
    """Puts the profile Chromium pins in chrome/build/pgo_profiles and returns its GN path"""
    bucket = bucket or GOOGLE_BUCKET
    name = google_profile_name(source_tree, arm)
    profile = Path(source_tree, PROFILE_DIR, name)
    if is_profile(profile):
        print(f'PGO: Chromium\'s {target(arm)} profile is already there: {name}', flush=True)
    else:
        profile.parent.mkdir(parents=True, exist_ok=True)
        url = f'{bucket}/{name}'
        print(f'PGO: downloading Chromium\'s {target(arm)} profile {url}', flush=True)
        download(url, profile)
        size = profile.stat().st_size / 2**20
        print(f'PGO: {name}, {size:.0f} MiB', flush=True)
    return f'//{PROFILE_DIR.as_posix()}/{name}'


def official_args(arm, helium_args, source_tree, bucket=None):
    """GN args that give an official build its PGO profile, over helium-windows' args.gn

    helium_args is helium-windows' args.gn, parsed. Returns {} when it already names a usable
    profile or does not optimize with one (a PGO instrumentation build); raises PgoProfileError
    when neither Helium's nor Chromium's profile can be had.
    """
    phase = gn_value(helium_args.get('chrome_pgo_phase', '2'))
    if phase != '2':
        print(f'PGO: chrome_pgo_phase={phase} in helium-windows\' args, not adding a profile',
              flush=True)
        return {}

    helium = helium_args.get('pgo_data_path')
    if helium:
        if is_profile(source_path(source_tree, helium)):
            print(f'PGO: Helium\'s profile {gn_value(helium)}', flush=True)
            return {}
        print(f'PGO: Helium\'s profile {gn_value(helium)} is not a profile, ignoring it',
              flush=True)
    else:
        print(f'PGO: Helium has no {target(arm)} profile for this Chromium version', flush=True)

    try:
        path = fetch_google_profile(source_tree, arm, bucket)
    except PgoProfileError as error:
        raise PgoProfileError(
            f'no PGO profile for the official {target(arm)} build: Helium publishes none for '
            f'this Chromium version, and Chromium\'s could not be fetched ({error}). '
            'Build with --profile fast, or try again once one of them is available.') from error
    return {'pgo_data_path': f'"{path}"'}


def github_error(message):
    """Prints message as an error annotation in GitHub Actions"""
    if os.environ.get('GITHUB_ACTIONS'):
        print(f'::error title=PGO profile::{message}', flush=True)
