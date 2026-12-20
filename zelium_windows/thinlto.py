# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The linker's ThinLTO cache from one build to the next (README.md, "ThinLTO cache").

lld-link keeps the native object it generated for each ThinLTO module in out\\Default\\thinlto-cache
(Chromium's /lldltocache), as llvmcache-<KEY>, where KEY hashes the module's bitcode, what it
imports and exports, the symbol resolutions and the code generation options (computeLTOCacheKey in
llvm/lib/LTO/LTO.cpp). A link of chrome.dll whose modules mostly did not change reads most of them
from there instead of generating them again. This moves those entries between builds as one
archive: the stage that finishes the build packs it, a job that runs no build code (build-steps.yml's
thinlto job) attests and publishes it, and the first stage of the next build unpacks it once the
stage action verified it. The tree carries the cache from stage to stage.

Which entries go in: lld-link sets an entry's access time when it reads it (OF_UpdateAtime, which
LLVM's Windows code applies itself: NTFS does not keep access times by default) and writes a new
one for each module it generates. mark sets every entry's times two days back before a stage
builds, note (at the end of each stage that did not finish) and pack (in the one that did) take
those with a later time. The stage that links chrome.dll is not always the last one, so what each
stage used is kept in the tree, in zelium-thinlto-state.json.

  salt OUT_DIR                        the digest of the link configuration, which LLVM's key does
                                      not cover in full ("FIXME: Hash more of Options"): clang's
                                      revision, the link rules, and the ldflags and libs of the
                                      links of chrome.dll, chrome.exe, setup.exe and
                                      mini_installer.exe. An archive of another salt is not unpacked
  restore ARCHIVE SLOT OUT_DIR        unpacks a verified archive of SLOT into OUT_DIR\\thinlto-cache
                                      when its salt is the tree's, and writes zelium-thinlto-base:
                                      'restored <SHA-256 of the archive>', else 'cold'
  mark OUT_DIR                        before a stage builds (build.py): sets the entries' times back
  note OUT_DIR                        after a stage that did not finish: records what it used
  pack OUT_DIR ARCHIVE SLOT           after the stage that finished: archives what the build used
  check ARCHIVE SLOT                  checks an archive's format and slot (the job that attests it)
  aside OUT_DIR CHECK_DIR             the check (the package job, when main.yml's plan asks): moves
                                      the cache and the chrome.dll linked with it to CHECK_DIR, so
                                      that build.py links chrome.dll again with an empty cache
  verdict CHECK_DIR OUT_DIR           then compares the two chrome.dll, and every entry the cold
                                      link wrote with the one of the same key that the build used;
                                      any difference means the cache changed the output

Archives are tar (zstd), a metadata member zelium-thinlto.json first, then the entries, all of them
regular files with fixed owners, modes and times. Results go to GITHUB_OUTPUT as name=value.

Runs as a script too (python zelium_windows/thinlto.py ...), with no import of the package: the
publishing job checks out this file alone.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

FORMAT = 'zelium-thinlto-win-1'
META = 'zelium-thinlto.json'
CACHE_DIR = 'thinlto-cache'
# In OUT_DIR, carried by the tree from stage to stage.
BASE_FILE = 'zelium-thinlto-base'
STATE_FILE = 'zelium-thinlto-state.json'
ENTRY = re.compile(r'llvmcache-[0-9A-Fa-f]{40,64}')
# mark sets every entry's times this far back; an entry with a time after half of it was read or
# written since. Not further: lld prunes entries it has not read for a week (prune_after), and the
# links of chrome.dll and chrome.exe run at the same time, so the one that ends first would delete
# entries that the other has yet to read.
MARK_BACK = 2 * 86400
MAX_META = 64 << 10
# The biggest archive pack writes; the stage action fetches none bigger (remote-cache.ps1).
MAX_ARCHIVE = 8 << 30
MAX_ENTRY = 4 << 30
MAX_TOTAL = 64 << 30
MAX_ENTRIES = 400000
MAX_STATE = 64 << 20
LINKED = ('chrome.dll', 'chrome.exe', 'setup.exe', 'mini_installer.exe')
LINK_EDGE = re.compile(
    rb'^build (?:\./)?((?:chrome|setup|mini_installer)\.(?:dll|exe))(?=[ :|])[^\n]*?: '
    rb'(?:link|solink) ', re.M)
LINK_VARS = re.compile(rb'^  (ldflags|libs) = (.*)$')
LINK_RULES = (b'link', b'solink')
# The build's date (build/compute_build_timestamp.py), which changes with every Chromium and has no
# say in code generation.
TIMESTAMP = re.compile(rb'\s*/TIMESTAMP:[0-9]+')
# The Python that runs the link wrapper, by its absolute path: the runner image's, which an image
# update moves.
PYTHON = re.compile(rb'"?[A-Za-z]:[\\/][^"\s]*[\\/]python[0-9.]*(?:\.exe)?"?', re.I)
SLOT = re.compile(r'[A-Za-z0-9_.-]{1,64}')
BASE = re.compile(r'restored [0-9a-f]{64}|cold')

_O_BINARY = getattr(os, 'O_BINARY', 0)
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)


class Refused(Exception):
    """The input is not what this script writes, or not of this tree"""


def output(**values):
    path = os.environ.get('GITHUB_OUTPUT')
    lines = ''.join(f'{key}={value}\n' for key, value in values.items())
    if path:
        with open(path, 'a', encoding='utf-8') as stream:
            stream.write(lines)
    sys.stdout.write(lines)


def regular(path):
    """Whether path is a regular file, and not a link to one"""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def real_dir(path):
    """Whether path is a directory, and not a link or junction to one"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_reparse_tag', 0)


def open_regular(path, flags=os.O_RDONLY, mode=0o644):
    """A file descriptor of a regular file, opened without following a link where the system can
    tell (O_NOFOLLOW); elsewhere (Windows) path is checked first"""
    if not flags & os.O_CREAT and not regular(path):
        raise Refused(f'{path} is not a regular file')
    fd = os.open(path, flags | _O_BINARY | _O_NOFOLLOW, mode)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused(f'{path} is not a regular file')
    return fd


def read_regular(path, limit):
    """The bytes of a regular file, at most limit of them"""
    with os.fdopen(open_regular(path), 'rb') as stream:
        # Most Ninja files are tiny. Do not reserve the entire size limit
        # on Windows for each of the thousands of reads.
        size = os.fstat(stream.fileno()).st_size
        if size > limit:
            raise Refused(f'{path} is over {limit} bytes')
        data = stream.read(size + 1)
    if len(data) != size:
        raise Refused(f'{path} changed while reading')
    return data


def sha256_file(path):
    digest = hashlib.sha256()
    with os.fdopen(open_regular(path), 'rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def lld_sets_access_times():
    """Whether lld-link sets an entry's access time itself when it reads one: on Windows
    (OF_UpdateAtime in llvm/lib/Support/Windows/Path.inc)"""
    return os.name == 'nt'


def set_times(path, when):
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, (when, when), follow_symlinks=False)
    else:
        os.utime(path, (when, when))


def link_edges(path):
    data = read_regular(path, 256 << 20)
    rules = []
    for edge in LINK_EDGE.finditer(data):
        values = {}
        # Avoid splitting the rest of the file for every matching edge.
        pos = data.find(b'\n', edge.end()) + 1
        while pos and data.startswith(b'  ', pos):
            end = data.find(b'\n', pos)
            line = data[pos:end if end >= 0 else None].removesuffix(b'\r')
            match = LINK_VARS.match(line)
            if match:
                values[match.group(1)] = match.group(2)
            pos = end + 1
        rules.append((edge.group(1).decode(), values))
    return rules


def salt(out_dir):
    out_dir = Path(out_dir)
    src_dir = out_dir.parent.parent
    key = os.environ.get('HELIUM_KEY', '')
    if not re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){3}-[0-9a-f]{12}', key):
        raise Refused('missing or invalid Helium version and revision')
    digest = hashlib.sha256(b'zelium-thinlto-win-salt-1\0')
    digest.update(key.encode() + b'\0')
    llvm = src_dir / 'third_party' / 'llvm-build' / 'Release+Asserts'
    if regular(llvm / 'cr_build_revision'):
        digest.update(read_regular(llvm / 'cr_build_revision', 4096))
    else:
        # A tree without the stamp: the linker itself, then.
        digest.update(b'lld-link.exe ' + sha256_file(llvm / 'bin' / 'lld-link.exe').encode())
    digest.update(b'\0')

    toolchain = read_regular(out_dir / 'toolchain.ninja', 1 << 30)
    for name in LINK_RULES:
        rule = re.search(rb'^rule ' + name + rb'\n((?:  .*\n)+)', toolchain, re.M)
        if not rule:
            raise Refused(f'toolchain.ninja has no {name.decode()} rule')
        digest.update(name + b'\0' + PYTHON.sub(b'python', rule.group(1)).replace(b'\r', b''))

    edges = {}
    count = 0
    started = time.monotonic()
    # Read a directory at a time to bound outstanding work. Only the small
    # sets of link variables leave the workers. Keep checking for duplicates.
    def fail(error):
        raise error

    with ThreadPoolExecutor(max_workers=4) as readers:
        for root, _, files in os.walk(out_dir / 'obj', onerror=fail, followlinks=False):
            paths = [Path(root) / name for name in files if name.endswith('.ninja')]
            count += len(paths)
            for rules in readers.map(link_edges, paths):
                for target, values in rules:
                    if target in edges:
                        raise Refused(f'two link edges for {target}')
                    edges[target] = values
    print(f'ThinLTO: scanned {count} Ninja files in {time.monotonic() - started:.2f}s',
          file=sys.stderr, flush=True)
    if 'chrome.dll' not in edges:
        raise Refused('no link edge for chrome.dll in out\\Default\\obj')
    for target in sorted(edges):
        digest.update(target.encode() + b'\0')
        for key in (b'ldflags', b'libs'):
            digest.update(key + b'=' + TIMESTAMP.sub(b'', edges[target].get(key, b'')) + b'\0')
    return digest.hexdigest()


def cache_entries(cache_dir):
    """Regular files of the cache directory named as lld names them, by name, with their times.
    Not DirEntry.stat(): on Windows that is the directory listing's copy of the times, which NTFS
    may not have brought up to date with the access time lld-link set on the file."""
    if not real_dir(cache_dir):
        return {}
    entries = {}
    with os.scandir(cache_dir) as listing:
        names = [entry.name for entry in listing if ENTRY.fullmatch(entry.name)]
    for name in names:
        try:
            info = os.lstat(os.path.join(cache_dir, name))
        except FileNotFoundError:
            continue  # lld-link pruned it
        if stat.S_ISREG(info.st_mode):
            entries[name] = info
    return entries


def load_state(out_dir):
    """What mark and note recorded in the tree: {'mode', 'touched_after', 'used', 'written'}"""
    path = Path(out_dir) / STATE_FILE
    try:
        state = json.loads(read_regular(path, MAX_STATE))
        mode, after = state['mode'], float(state['touched_after'])
        used, written = set(state['used']), set(state['written'])
        if mode not in ('atime', 'all') or not all(ENTRY.fullmatch(name) for name in used | written):
            raise ValueError(mode)
    except (OSError, Refused, ValueError, KeyError, TypeError):
        return None
    return {'mode': mode, 'touched_after': after, 'used': used, 'written': written}


def save_state(out_dir, state):
    path = Path(out_dir) / STATE_FILE
    partial = path.with_name(path.name + '.partial')
    partial.write_text(json.dumps({
        'mode': state['mode'],
        'touched_after': state['touched_after'],
        'used': sorted(state['used']),
        'written': sorted(state['written']),
    }) + '\n', encoding='utf-8')
    partial.replace(path)


def mark(out_dir):
    """Sets the times of every entry MARK_BACK back. On Windows lld-link moves an entry's access
    time when it reads one. Elsewhere (a try of this on Linux) the file system has to show that it
    keeps access times; with noatime, nothing could tell the entries the link read from unused
    ones, so then pack takes them all."""
    out_dir = Path(out_dir)
    cache_dir = out_dir / CACHE_DIR
    entries = cache_entries(cache_dir)
    previous = load_state(out_dir)
    now = time.time()
    back = now - MARK_BACK
    mode = 'atime'
    if entries and not lld_sets_access_times():
        probe = cache_dir / min(entries)
        set_times(probe, back)
        with os.fdopen(open_regular(probe), 'rb') as stream:
            stream.read(1)
        if os.lstat(probe).st_atime <= now - MARK_BACK / 2:
            mode = 'all'
    for name in entries:
        set_times(cache_dir / name, back if mode == 'atime' else now)
    save_state(out_dir, {
        'mode': mode,
        'touched_after': now - MARK_BACK / 2,
        'used': previous['used'] if previous else set(),
        'written': previous['written'] if previous else set(),
    })
    print(f'{len(entries)} ThinLTO cache entries marked ({mode})')
    output(mode=mode, entries=len(entries))


def note(out_dir, quiet=False):
    """Adds the entries this stage read or wrote to the state; returns it, and the entries"""
    out_dir = Path(out_dir)
    entries = cache_entries(out_dir / CACHE_DIR)
    state = load_state(out_dir)
    if state is None:
        raise Refused(f'no {STATE_FILE}: the cache was not marked before the build')
    after = state['touched_after']
    if state['mode'] == 'atime':
        used = {name for name, info in entries.items() if max(info.st_atime, info.st_mtime) > after}
        written = {name for name in used if entries[name].st_mtime > after}
    else:
        used, written = set(entries), set()
    state['used'] |= used
    state['written'] |= written
    save_state(out_dir, state)
    if not quiet:
        print(f'{len(entries)} entries in the ThinLTO cache; this stage read or wrote {len(used)} '
              f'({len(written)} written), the build so far {len(state["used"])}')
        output(used=len(state['used']))
    return state, entries


def tarinfo(name, size):
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = 0o644
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    return info


class _Bytes:

    def __init__(self, data):
        self.data, self.offset = data, 0

    def read(self, size=-1):
        end = len(self.data) if size < 0 else self.offset + size
        chunk = self.data[self.offset:end]
        self.offset += len(chunk)
        return chunk


def write_archive(archive, slot, salt_digest, cache_dir, names):
    total = sum(os.lstat(cache_dir / name).st_size for name in names)
    meta = json.dumps({
        'format': FORMAT,
        'slot': slot,
        'salt': salt_digest,
        'entries': len(names),
        'bytes': total,
    }, sort_keys=True).encode() + b'\n'
    archive = Path(archive)
    archive.parent.mkdir(parents=True, exist_ok=True)
    partial = archive.with_name(archive.name + '.partial')
    with open(partial, 'wb') as out:
        zstd = subprocess.Popen(['zstd', '-q', '-T0', '-3', '-c'], stdin=subprocess.PIPE,
                                stdout=out)
        try:
            with tarfile.open(fileobj=zstd.stdin, mode='w|', format=tarfile.PAX_FORMAT) as tar:
                tar.addfile(tarinfo(META, len(meta)), fileobj=_Bytes(meta))
                for name in names:
                    with os.fdopen(open_regular(cache_dir / name), 'rb') as stream:
                        size = os.fstat(stream.fileno()).st_size
                        tar.addfile(tarinfo(name, size), fileobj=stream)
        finally:
            zstd.stdin.close()
            if zstd.wait() != 0:
                raise Refused('zstd failed')
    partial.replace(archive)
    return total


def read_base(out_dir):
    """zelium-thinlto-base: 'restored <SHA-256>' or 'cold'; 'cold' when it is not there"""
    path = Path(out_dir) / BASE_FILE
    if not regular(path):
        return 'cold'
    text = read_regular(path, 128).decode('ascii', 'replace').strip()
    return text if BASE.fullmatch(text) else 'cold'


def pack(out_dir, archive, slot):
    out_dir = Path(out_dir)
    cache_dir = out_dir / CACHE_DIR
    state, entries = note(out_dir, quiet=True)
    used = sorted(name for name in state['used'] if name in entries)
    hits = sum(1 for name in used if name not in state['written'])
    if len(used) > MAX_ENTRIES:
        raise Refused(f'{len(used)} entries, over {MAX_ENTRIES}')
    base = read_base(out_dir)
    base_sha = base.split()[1] if base.startswith('restored ') else 'cold'
    print(f'{len(entries)} entries in {cache_dir}; {len(used)} read or written by this build '
          f'({hits} read and not written again); it started from '
          + (f'the archive {base_sha[:12]}' if base_sha != 'cold' else 'an empty cache'))
    if not used:
        output(entries=0, hits=0, bytes=0, sha256='', base=base_sha)
        return
    total = write_archive(archive, slot, salt(out_dir), cache_dir, used)
    size = os.path.getsize(archive)
    if size > MAX_ARCHIVE:
        os.remove(archive)
        raise Refused(f'the archive is {size} bytes, over {MAX_ARCHIVE}: not published')
    print(f'{archive}: {size} bytes, {total} unpacked')
    output(entries=len(used), hits=hits, bytes=total, sha256=sha256_file(archive), base=base_sha)


def read_archive(archive, slot, on_meta=None, on_entry=None):
    """Streams an archive and checks it on the way: the metadata member first, then only regular
    files named as lld names its entries, each once, as many as the metadata says. on_meta(meta)
    may return False to stop after the metadata; on_entry(name, stream, size) gets each entry."""
    zstd = subprocess.Popen(['zstd', '-q', '-d', '-c', '--', str(archive)], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=zstd.stdout, mode='r|') as tar:
            meta = None
            seen = set()
            total = 0
            for member in tar:
                if meta is None:
                    if (member.name != META or not member.isreg() or member.issparse()
                            or member.size > MAX_META):
                        raise Refused(f'the archive does not start with {META}')
                    meta = json.loads(tar.extractfile(member).read())
                    if not isinstance(meta, dict) or meta.get('format') != FORMAT:
                        raise Refused(f'the archive is not {FORMAT}')
                    if meta.get('slot') != slot:
                        raise Refused(f'the archive is of slot {meta.get("slot")!r}, not {slot!r}')
                    for key in ('entries', 'bytes'):
                        if not isinstance(meta.get(key), int) or meta[key] < 0:
                            raise Refused(f'the archive\'s {key} is not a count')
                    if not re.fullmatch(r'[0-9a-f]{64}', str(meta.get('salt'))):
                        raise Refused('the archive has no salt')
                    if meta['entries'] > MAX_ENTRIES or meta['bytes'] > MAX_TOTAL:
                        raise Refused('the archive is too big')
                    if on_meta is not None and on_meta(meta) is False:
                        return meta
                    continue
                if not member.isreg() or member.issparse() or not ENTRY.fullmatch(member.name):
                    raise Refused(f'unexpected member {member.name!r} in the archive')
                if member.name in seen:
                    raise Refused(f'{member.name} is twice in the archive')
                if member.size > MAX_ENTRY:
                    raise Refused(f'{member.name} is over {MAX_ENTRY} bytes')
                seen.add(member.name)
                total += member.size
                if len(seen) > meta['entries'] or total > meta['bytes']:
                    raise Refused('the archive holds more than its metadata says')
                if on_entry is not None:
                    on_entry(member.name, tar.extractfile(member), member.size)
            if meta is None:
                raise Refused('the archive is empty')
            if len(seen) != meta['entries'] or total != meta['bytes']:
                raise Refused('the archive holds less than its metadata says')
            return meta
    except (tarfile.TarError, ValueError, UnicodeDecodeError) as error:
        raise Refused(f'not a readable archive: {error}') from error
    finally:
        zstd.stdout.close()
        zstd.kill()
        zstd.wait()


def check(archive, slot):
    meta = read_archive(archive, slot)
    print(f'{archive}: {meta["entries"]} entries, {meta["bytes"]} bytes, slot {slot}')
    output(entries=meta['entries'], bytes=meta['bytes'])


def write_base(out_dir, base):
    path = Path(out_dir) / BASE_FILE
    if os.path.lexists(path) and not regular(path):
        raise Refused(f'{path} is not a regular file')
    path.write_text(base + '\n', encoding='ascii')


def restore(archive, slot, out_dir, expected_sha=None):
    """Unpacks the archive when its salt is the tree's. Writes zelium-thinlto-base either way:
    the tree links with this cache or none, whatever a later stage could fetch."""
    out_dir = Path(out_dir)
    cache_dir = out_dir / CACHE_DIR
    staging = out_dir / (CACHE_DIR + '.restore')
    if not real_dir(out_dir):
        raise Refused(f'{out_dir} is not a directory')
    write_base(out_dir, 'cold')
    if os.path.lexists(cache_dir) and not real_dir(cache_dir):
        raise Refused(f'{cache_dir} is not a directory')
    sha = sha256_file(archive)
    if expected_sha is not None and sha != expected_sha:
        raise Refused('the archive is not the one the stage action verified')
    current = salt(out_dir)
    if os.path.lexists(staging):
        shutil.rmtree(staging)
    staging.mkdir()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL

    def on_meta(meta):
        return meta['salt'] == current

    def on_entry(name, stream, size):
        with os.fdopen(open_regular(staging / name, flags), 'wb') as out:
            shutil.copyfileobj(stream, out, 1 << 20)
            if out.tell() != size:
                raise Refused(f'{name} is cut short')

    try:
        meta = read_archive(archive, slot, on_meta, on_entry)
        if meta['salt'] != current:
            print(f'Not restored: the archive was linked with another configuration (salt '
                  f'{meta["salt"][:12]}, this tree {current[:12]})')
            output(status='stale', restored=0)
            return
        # Move the complete directory so a failed restore never looks like a cold link.
        names = os.listdir(staging)
        if cache_dir.exists():
            cache_dir.rmdir()  # only an empty directory may be replaced
        write_base(out_dir, f'restored {sha}')
        staging.rename(cache_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(f'Restored {len(names)} ThinLTO cache entries ({meta["bytes"]} bytes) into {cache_dir}')
    output(status='restored', restored=len(names))


def before_build(out_dir, environ=None):
    """build.py, before siso: once per build (the first stage), restores the archive the stage
    action verified (ZELIUM_THINLTO_ARCHIVE, still of the SHA-256 it verified,
    ZELIUM_THINLTO_SHA256); in each stage of a build that publishes its cache
    (ZELIUM_THINLTO_MARK=true), marks the entries. Never fails the build: without the cache, the
    link generates every module itself."""
    environ = os.environ if environ is None else environ
    slot = environ.get('ZELIUM_THINLTO_SLOT', '')
    if not slot:
        return
    out_dir = Path(out_dir)
    try:
        if not SLOT.fullmatch(slot):
            raise Refused(f'invalid slot {slot!r}')
        archive = environ.get('ZELIUM_THINLTO_ARCHIVE', '')
        if not os.path.lexists(out_dir / BASE_FILE):
            if archive and regular(archive):
                try:
                    restore(archive, slot, out_dir, environ.get('ZELIUM_THINLTO_SHA256', '').lower())
                finally:
                    os.remove(archive)
            else:
                write_base(out_dir, 'cold')
                print('No ThinLTO cache to restore: the build links without one')
        if environ.get('ZELIUM_THINLTO_MARK') == 'true':
            mark(out_dir)
    except (OSError, Refused) as error:
        print(f'::warning title=ThinLTO cache::{escape(str(error))}', flush=True)
    sys.stdout.flush()


def aside(out_dir, check_dir):
    out_dir, check_dir = Path(out_dir), Path(check_dir)
    cache_dir = out_dir / CACHE_DIR
    binary = out_dir / 'chrome.dll'
    if not real_dir(cache_dir):
        raise Refused(f'{cache_dir} is not a directory')
    if not regular(binary):
        raise Refused(f'{binary} is not a regular file')
    check_dir.mkdir()
    cache_dir.rename(check_dir / 'warm')
    binary.rename(check_dir / 'chrome.dll')
    print(f'Set aside {len(cache_entries(check_dir / "warm"))} entries and chrome.dll in '
          f'{check_dir}')


def put_back(check_dir, out_dir):
    """After a check that could not link: the cache and chrome.dll as they were"""
    check_dir, out_dir = Path(check_dir), Path(out_dir)
    cache_dir = out_dir / CACHE_DIR
    if real_dir(check_dir / 'warm'):
        if real_dir(cache_dir):
            shutil.rmtree(cache_dir)
        (check_dir / 'warm').rename(cache_dir)
    if regular(check_dir / 'chrome.dll'):
        os.replace(check_dir / 'chrome.dll', out_dir / 'chrome.dll')
    print(f'Put the ThinLTO cache and chrome.dll back in {out_dir}')


def verdict(check_dir, out_dir):
    check_dir, out_dir = Path(check_dir), Path(out_dir)
    differ = compare(check_dir / 'warm', out_dir / CACHE_DIR)
    binary = out_dir / 'chrome.dll'
    if not regular(binary):
        raise Refused(f'{binary} is not a regular file')
    same_binary = same_file(check_dir / 'chrome.dll', binary)
    print('chrome.dll: ' + ('identical' if same_binary else 'DIFFERS') + ' with and without the cache')
    result = 'identical' if same_binary and not differ else 'differ'
    output(result=result, binary='identical' if same_binary else 'differ')


def compare(warm_dir, cold_dir):
    """Every entry of the link without the cache (cold) against the one of the same key that the
    link with the cache used or wrote (warm). Whether any differs."""
    warm, cold = cache_entries(warm_dir), cache_entries(cold_dir)
    same, differ, missing = 0, [], []
    for name in sorted(cold):
        if name not in warm:
            missing.append(name)
            continue
        if same_file(Path(warm_dir) / name, Path(cold_dir) / name):
            same += 1
        else:
            differ.append(name)
    print(f'{len(cold)} entries without the cache, {len(warm)} with it: {same} identical, '
          f'{len(differ)} differ, {len(missing)} only without the cache')
    for name in differ[:50]:
        print(f'DIFFERS: {name}')
    output(identical=same, differ=len(differ), missing=len(missing))
    return bool(differ or missing or not cold)


def same_file(left, right):
    with os.fdopen(open_regular(left), 'rb') as a, os.fdopen(open_regular(right), 'rb') as b:
        if os.fstat(a.fileno()).st_size != os.fstat(b.fileno()).st_size:
            return False
        while True:
            x, y = a.read(1 << 20), b.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def escape(message):
    """A workflow command's message: names under out\\Default come from the build, and a line
    break in one must not start a command of its own."""
    return message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def main(argv):
    commands = {
        'salt': (1, lambda out_dir: print(salt(out_dir))),
        'restore': (3, restore),
        'mark': (1, mark),
        'note': (1, note),
        'pack': (3, pack),
        'check': (2, check),
        'aside': (2, aside),
        'put-back': (2, put_back),
        'verdict': (2, verdict),
    }
    if len(argv) < 2 or argv[1] not in commands or len(argv) - 2 != commands[argv[1]][0]:
        print(__doc__, file=sys.stderr)
        return 2
    args = argv[2:]
    if argv[1] in ('pack', 'check', 'restore'):
        slot = args[2] if argv[1] == 'pack' else args[1]
        if not SLOT.fullmatch(slot):
            print(f'invalid slot {slot!r}', file=sys.stderr)
            return 2
    try:
        commands[argv[1]][1](*args)
        return 0
    except (Refused, OSError) as error:
        print(f'::warning title=ThinLTO cache::{escape(str(error))}')
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
