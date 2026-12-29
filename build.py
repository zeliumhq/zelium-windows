#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Zelium build script for Windows.

Prepares the source tree the way helium-windows' build.py does, with zelium's patches and files
added after Helium's patches and before Helium's substitutions, then builds the release targets.

    python build.py [--profile official|fast] [--zelium DIR] [-j N] [--arm]

In CI (--ci START), a run stops before the job's time is up and exits with 42; the next stage
continues in the same tree (see .github/actions/stage and zelium_windows/stage.py). The stage
action runs it under zelium_ci's `cache run`, and it reports what the action needs through
ZELIUM_CHILD_OUTPUT, never GITHUB_OUTPUT (zelium_windows/ci.py).

With --warm SHARD/SHARDS (the remote cache's warm-up for a newer Helium,
.github/workflows/warm-helium-shard.yml), zelium's patches go in file by file, as far as they apply
(zelium_ci.warm), and the build compiles only this shard's share of the compiles; a compile that
fails is reported, not fatal. With --warm-exact as well (a reproducibility build's shards, main.yml's
repro), zelium's patches go in whole, as a build applies them: the shard compiles exactly what the
build will.

With ZELIUM_REMOTE_CACHE=read|write and SISO_REAPI_ADDRESS set to reapi-trust-proxy (as `cache run`
sets them), siso looks results up in zelium's remote cache and runs every step itself
(zelium_ci.siso).

With ZELIUM_THINLTO_SLOT set (the stage action, for the official x64 build with the remote cache),
the linker's ThinLTO cache that an earlier build left is unpacked into the tree once, and marked
before each stage of a build that writes the remote cache, so that the stage that finishes can
pack the entries the build used; that stage also compares the link with one without the cache
when the plan asks for it and the job has the time (zelium_windows/ci.py, zelium_ci.thinlto).
"""

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Puts helium-windows, helium-chromium/utils and zelium's CI package on sys.path.
import zelium_windows  # pylint: disable=unused-import
from zelium_windows import (ROOT_DIR, WINDOWS_PATCHES, ZELIUM_DIR, branding, ci,
                            helium_downloads, patching, pgo, profiles, stage, strings)
from zelium_ci import gn_args, platforms, siso, warm

# pylint: disable=wrong-import-order
from scripts import DOWNLOAD_CACHE, OUT_DIR, SOURCE_TREE, gn, remoteexec, source  # helium-windows
from scripts.toolchain import make_tmp_paths  # helium-windows
from _common import USE_REGISTRY, ExtractorEnum  # helium-chromium/utils

# GitHub stops a job after ZELIUM_JOB_MINUTES (6 hours). The build stops 45 minutes before that,
# leaving time to stop siso (5 minutes at most, see zelium_windows/stage.py), pack the tree and
# upload it, twice if need be: on a 4-core windows-2025 a third of a build, 26 GB, packed into
# 4.7 GB in 5 minutes and uploaded in under one, and a whole official tree takes some 15 minutes.
# ZELIUM_STAGE_SECONDS sets another deadline, in seconds from the job's start.
_CI_STAGE_SECONDS = float(os.environ.get('ZELIUM_STAGE_SECONDS') or
                          (int(os.environ.get('ZELIUM_JOB_MINUTES') or 360) - 45) * 60)

ADAPTER = platforms.get('windows')

# Zelium does not ship chromedriver, which helium-windows also builds.
TARGETS = ('chrome', 'setup', 'mini_installer')

# Which zelium commit the tree holds, so a later stage never mixes in another one.
_REVISION_STAMP = SOURCE_TREE / '.zelium-revision'

# Where the tree was prepared. siso's state and some depfiles hold absolute paths, so a tree that
# a later stage unpacks somewhere else (another drive, see prepare-environment) rebuilds nearly
# everything.
_PATH_STAMP = SOURCE_TREE / '.zelium-path'


def zelium_revision(zelium_dir):
    """The zelium commit being built: ZELIUM_REVISION, else the checkout's HEAD"""
    revision = os.environ.get('ZELIUM_REVISION')
    if revision:
        return revision
    try:
        return subprocess.run(['git', '-C', str(zelium_dir), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--7z-path', dest='sevenz_path', default=USE_REGISTRY,
                        help='7-Zip\'s 7z binary, or _use_registry. Default: %(default)s')
    parser.add_argument('--winrar-path', dest='winrar_path', default=USE_REGISTRY,
                        help='WinRAR\'s winrar.exe, or _use_registry. Default: %(default)s')
    parser.add_argument('-j', type=int, dest='thread_count', help='Parallel build jobs')
    parser.add_argument('--ci', type=int, metavar='START',
                        help='Unix time the CI job started; stop in time and exit with 42')
    parser.add_argument('--arm', action='store_true', help='Build for ARM64')
    parser.add_argument('--profile', choices=profiles.PROFILES, default='official',
                        help='GN configuration. Default: %(default)s')
    parser.add_argument('--zelium', type=Path, default=ZELIUM_DIR,
                        help='zeliumhq/zelium checkout. Default: %(default)s')
    parser.add_argument('--warm', metavar='SHARD/SHARDS',
                        help='Compile one shard of the remote cache warm-up (see above)')
    parser.add_argument('--warm-exact', action='store_true',
                        help='With --warm: apply zelium\'s patches whole, as a build does, for the '
                        'Helium this repository pins (see above)')
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument('--tarball', dest='tarball', action='store_true',
                         help='Download prepared Chromium archives (default for x64)')
    sources.add_argument('--clone', dest='tarball', action='store_false',
                         help='Clone Chromium with gclient (default for ARM64)')
    parser.set_defaults(tarball=None)
    args = parser.parse_args()
    if args.tarball is None:
        args.tarball = not args.arm
    if args.tarball and args.arm:
        parser.error('the prepared Windows archive targets x64; use --clone for ARM64')
    if args.warm:
        try:
            args.warm = tuple(int(n) for n in args.warm.split('/'))
            if len(args.warm) != 2 or not 1 <= args.warm[0] <= args.warm[1] <= warm.MAX_SHARDS:
                raise ValueError
        except ValueError:
            parser.error(f'--warm takes SHARD/SHARDS, 1 <= SHARD <= SHARDS <= {warm.MAX_SHARDS}')
        if args.profile != 'official' or args.arm:
            parser.error('--warm builds the official x64 profile only')
    elif args.warm_exact:
        parser.error('--warm-exact goes with --warm')
    args.zelium = args.zelium.resolve()
    if not (args.zelium / 'patches' / 'series').is_file():
        parser.error(f'no zelium checkout at {args.zelium}; check out zeliumhq/zelium there or '
                     'pass --zelium')
    return args


def prepare_source(args, revision):
    SOURCE_TREE.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_CACHE.mkdir(parents=True, exist_ok=True)

    # The Chromium archive is 2.5 GB from a CDN that breaks off now and then.
    helium_downloads.retry_failures()
    source.fetch(args.tarball, args.arm, {
        ExtractorEnum.SEVENZIP: args.sevenz_path,
        ExtractorEnum.WINRAR: args.winrar_path,
    })
    source.prune()
    # helium-chromium's patches and chromium/ files, then helium-windows' patches.
    source.apply_patches()
    # zelium's, at the point its Linux build applies them: after Helium's patches, before the
    # substitutions (which zelium's patches are not written against).
    patch_bin = source._PATCH_BIN  # pylint: disable=protected-access
    if args.warm and not args.warm_exact:
        try:
            warm.apply(SOURCE_TREE, warm.zelium_layers(args.zelium, [
                ('zelium-windows', WINDOWS_PATCHES, ROOT_DIR / 'chromium')
            ]), report_path=SOURCE_TREE.parent / 'zelium-warm.json', patch_bin=patch_bin)
        except warm.WarmError as error:
            sys.exit(f'error: {error}')
    else:
        patching.apply_zelium(SOURCE_TREE, args.zelium, patch_bin)

    if remoteexec.enabled():
        remoteexec.fetch_linux_clang()
    # helium-windows' source.substitute() without the name substitution, and with zelium's
    # translations (zelium_windows/strings.py).
    try:
        strings.substitute(SOURCE_TREE, args.zelium)
    except strings.TranslationError as error:
        sys.exit(f'error: {error}')
    source.set_version()
    source.copy_resources()
    # zelium's logo over the one helium-windows' resources put in (zelium_windows/branding.py).
    try:
        branding.apply_branding(SOURCE_TREE, args.zelium)
    except branding.BrandingError as error:
        sys.exit(f'error: {error}')
    remoteexec.configure()
    _REVISION_STAMP.write_text(revision + '\n', encoding='utf-8')
    _PATH_STAMP.write_text(f'{SOURCE_TREE}\n', encoding='utf-8')


def default_jobs():
    """On a GitHub-hosted runner: one job per 3 GiB of RAM, at most one per CPU"""
    if os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.name != 'nt':
        return None

    class MemoryStatus(ctypes.Structure):  # pylint: disable=too-few-public-methods
        _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                    ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong),
                    ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong),
                    ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

    status = MemoryStatus(dwLength=ctypes.sizeof(MemoryStatus))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    return max(1, min(os.cpu_count() or 1, status.ullTotalPhys // (3 << 30)))


def remote_cache_mode():
    """ZELIUM_REMOTE_CACHE as `cache run` sets it: 'off', 'read' or 'write'; with read and write,
    SISO_REAPI_ADDRESS is reapi-trust-proxy on loopback. Exits on a setting siso cannot use."""
    mode = (os.environ.get('ZELIUM_REMOTE_CACHE') or 'off').strip().lower()
    if mode not in siso.MODES:
        sys.exit(f'error: ZELIUM_REMOTE_CACHE is {mode!r}; expected one of {", ".join(siso.MODES)}')
    if mode != 'off':
        try:
            siso.check_address(os.environ.get('SISO_REAPI_ADDRESS', ''), ADAPTER.proxy_address)
        except siso.SisoError as error:
            sys.exit(f'error: ZELIUM_REMOTE_CACHE={mode} needs reapi-trust-proxy in '
                     f'SISO_REAPI_ADDRESS: {error}')
    return mode


def args_gn():
    return (OUT_DIR / 'args.gn').read_text(encoding='utf-8')


def check_remote_cache_args():
    """Exits unless OUT_DIR's args.gn builds with the remote cache. Also for a tree that a
    previous stage configured: the cache only works with what zelium_ci.siso expects."""
    try:
        siso.check_gn_args(gn_args.parse(args_gn()), require=ADAPTER.cache_gn_args)
    except (gn_args.GnArgsError, siso.SisoError) as error:
        sys.exit(f'error: {error}')


def siso_flags(cache, jobs):
    """siso's flags for the remote cache in mode cache, with jobs as -local_jobs (zelium_ci.siso);
    none for a tree that does not build with use_remoteexec and no cache"""
    if cache == 'off' and not siso.uses_remoteexec(args_gn()):
        return []
    # A tree that an earlier stage configured for the cache, built without it, runs offline.
    instance = os.environ.get('SISO_REAPI_INSTANCE') or ADAPTER.siso_instance
    try:
        return siso.flags(cache, os.environ.get('SISO_REAPI_ADDRESS'), instance,
                          address_kind=ADAPTER.proxy_address, jobs=jobs)
    except siso.SisoError as error:
        sys.exit(f'error: {error}')


def warm_targets(args):
    """The phony target of this warm-up shard's compiles, and siso's flags to find it"""
    shard, shards = args.warm
    siso = SOURCE_TREE / 'third_party' / 'siso' / 'cipd' / 'siso.exe'
    graph = OUT_DIR / 'zelium-warm-graph.jsonl'
    with open(graph, 'wb') as out:
        subprocess.run([str(siso), 'query', 'graph', '-C', str(OUT_DIR)], cwd=SOURCE_TREE,
                       stdout=out, check=True)
    try:
        with open(graph, encoding='utf-8') as stream:
            mine, stats = warm.pick(stream, shard, shards, ADAPTER)
    except warm.WarmError as error:
        sys.exit(f'error: {error}')
    except (KeyError, TypeError, ValueError) as error:
        sys.exit(f'error: siso\'s graph is not what zelium_ci.warm reads: {error!r}')
    finally:
        graph.unlink(missing_ok=True)
    (SOURCE_TREE.parent / 'zelium-warm-stats.json').write_text(json.dumps(stats) + '\n',
                                                           encoding='utf-8')
    print(f'{stats["compiles"]} compiles in the {stats["steps"]} steps of '
          f'{", ".join(ADAPTER.roots)}; shard {shard} of {shards} takes {len(mine)}', flush=True)
    print('compiles per shard: ' + ' '.join(str(c) for c in stats['shard_compiles']), flush=True)
    warm.write_ninja(OUT_DIR, mine)
    # -k 0: a compile that fails (a file of which zelium's patch went in, but not that of a
    # header it needs) stops nothing else.
    return ('zelium_warm',), ['-f', 'zelium_warm.ninja', '-k', '0']


def build(args, cache, stage_seconds=_CI_STAGE_SECONDS):
    """Runs siso: to the end, or in CI until stage_seconds into the job. Whether it finished: in
    CI False when the time ran out (siso saved its state for the next stage)."""
    jobs = args.thread_count or os.environ.get('ZELIUM_BUILD_JOBS') or default_jobs()
    jobs = str(jobs) if jobs else None
    targets = TARGETS
    # -local_jobs instead of -j, which autoninja turns into -remote_jobs with use_remoteexec.
    siso_args = siso_flags(cache, jobs)
    if siso_args:
        jobs = None
    if args.warm:
        targets, warm_args = warm_targets(args)
        siso_args = siso_args + warm_args
    if not args.ci:
        if siso_args:
            stage.autoninja(targets, jobs, None, siso_args)
        else:
            gn.autoninja(targets, jobs)
        return True

    timeout = int(stage_seconds - (int(time.time()) - args.ci))
    print(f'{timeout} seconds left for the build in this stage; siso state: '
          f'{stage.describe_state()}', flush=True)
    if timeout <= 0:
        return False
    # Not gn.autoninja(..., timeout): its stop cuts siso short of saving its state (see stage.py).
    try:
        with ci.siso_limits(cache):
            stage.autoninja(targets, jobs, timeout, siso_args)
    except SystemExit as stop:
        if stop.code != 42:
            raise
        return False
    except subprocess.CalledProcessError as error:
        if not args.warm:
            raise
        # What did compile is in the cache all the same; siso listed the failures above.
        print(f'Warm-up: some compiles of shard {args.warm[0]} failed (siso exited with '
              f'{error.returncode}); the rest are in the cache', flush=True)
    return True


def relink(args, cache):
    """build() for a comparison's link: False when it did not finish, also when it failed"""
    def run(stage_seconds):
        try:
            return build(args, cache, stage_seconds)
        except subprocess.CalledProcessError as error:
            print(f'The build failed: {error}', flush=True)
            return False
    return run


def main():
    args = parse_args()
    cache = remote_cache_mode()
    revision = zelium_revision(args.zelium)
    make_tmp_paths()  # ninja fails without TMP and TEMP, on a fresh runner too
    print(f'zelium {revision}, profile {args.profile}, {"arm64" if args.arm else "x64"}, '
          f'remote cache: {cache}', flush=True)

    # A CI stage after the first resumes the previous stage's tree.
    if not args.ci or not (SOURCE_TREE / 'BUILD.gn').exists():
        prepare_source(args, revision)
        if args.ci:
            # The unpacked archives are no longer needed, and a runner's disk is small.
            shutil.rmtree(DOWNLOAD_CACHE, ignore_errors=True)
    elif _REVISION_STAMP.is_file():
        built = _REVISION_STAMP.read_text(encoding='utf-8').strip()
        if revision not in ('unknown', built):
            sys.exit(f'The tree has zelium {built}, this checkout is {revision}')
    if args.ci and _PATH_STAMP.is_file():
        prepared = _PATH_STAMP.read_text(encoding='utf-8').strip()
        if prepared != str(SOURCE_TREE):
            print(f'warning: The tree was prepared in {prepared} and continues in {SOURCE_TREE}; '
                  'siso will rebuild most of it', flush=True)

    if not args.ci or not OUT_DIR.exists():
        # Before OUT_DIR exists: a later CI stage takes an existing OUT_DIR as configured.
        try:
            gn_text = profiles.windows_args(args.arm, args.profile)
        except pgo.PgoProfileError as error:
            pgo.github_error(str(error))
            sys.exit(f'error: {error}')
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / 'args.gn').write_text(gn_text, encoding='utf-8')
    if cache != 'off':
        check_remote_cache_args()
    if not args.ci or not (OUT_DIR / 'build.ninja').exists():
        gn.gen()
    if not args.warm:
        ci.before_build(OUT_DIR)
    finished = build(args, cache)
    if not args.ci:
        return
    if args.warm:
        ci.report({'finished': 'true' if finished else 'false'})
    elif not finished:
        ci.stopped(OUT_DIR)
    else:
        # The comparison's links read the cache but never write to it.
        finished = ci.finish(OUT_DIR, ROOT_DIR / 'thinlto-check',
                             relink(args, 'read' if cache == 'write' else cache))
    sys.exit(0 if finished else 42)


if __name__ == '__main__':
    main()
